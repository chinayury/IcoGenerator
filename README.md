# IcoGenerator

多尺寸 ICO 图标生成器。把常见图片（JPG / PNG / GIF / BMP / WebP / TIFF / ICO / SVG）转换为包含多个分辨率的 ICO 文件，适用于网站 favicon 与应用程序图标。

提供四套入口，共用同一套核心引擎：

| 形态 | 启动方式 | 适用场景 |
|---|---|---|
| 桌面版 GUI | `icogen desktop` | 单机日常使用，支持拖拽 |
| 本地网页版 | `icogen serve` 后访问 `/app` | 浏览器操作、批量处理 |
| 管理控制台 | `icogen serve` 后访问 `/admin` | 管理员配置对象存储、查看产物 |
| 命令行 | `icogen convert` | 服务器、脚本、CI 流水线 |

## 核心特性

- **一次生成多尺寸 ICO**，16/24/32/48/64/128/256 可任意组合
- **透明边框裁切**：可按 alpha 通道去除多余透明留白，并可保留少量裁切余量；默认关闭，历史输出不变
- **精确尺寸源图合成**：`icogen compose` 将设计师分别优化的 16/32/48px PNG 原样打包，不缩放、不裁切、不补边
- **非正方形图片不变形**：提供居中裁切（cover）、留边（contain）、PWA 安全区（maskable）、拉伸（stretch）四种策略；安全区比例与留边颜色均可调
- **内容留白可调**：主体按比例缩放居中（如 90%），四周留出呼吸空间
- **PNG 帧可选**：`--bitmap-format png` 同等画质压缩 ICO 体积（旧系统兼容时可保持默认 BMP 帧）
- **分级质量提示**：源图过小、无透明通道、逼近解码上限、体积超预算，并检查浅色/深色标签页对比度，按级别给出可操作建议
- **一站式站点物料包**：完整档（ICO、apple-touch-icon、android-chrome、maskable 变体、mstile、manifest、browserconfig、HTML 片段与自说明清单）与精简档（现代最小物料集）两档可选；源图为 SVG 时附带矢量 favicon；支持合并进既有 manifest.json
- **桌面版批量转换**：选择文件夹（含子目录）后台逐个转换，进度实时显示，单文件失败不影响其余
- **本地优先 + 可清理**：所有结果先落本地目录并登记元数据，`icogen clean` 保留最近 N 条防止无界增长
- **对象存储可选**：支持 S3 兼容存储（阿里云 OSS / 腾讯云 COS / MinIO / AWS S3），由管理员手动或定时上传，前台用户无感知
- **依赖极少**：运行时只需 Pillow 一个第三方库；S3 签名用标准库实现。SVG 输入为可选增强（装 cairosvg 才启用，未装则明确提示）

## 快速开始

```bash
pip install -r requirements.txt      # 安装依赖
python -m icogenerator desktop       # 启动桌面版（等价于 python -m icogenerator.cli desktop）
```

或者安装为命令行工具：

```bash
pip install -e .
icogen desktop     # 桌面版（单图 + 文件夹批量转换）
icogen serve       # 网页版 + 管理控制台
icogen info        # 查看当前配置与产物统计
icogen doctor      # 运行前环境自检
icogen clean       # 清理历史产物（保留最近 N 条）
```

命令行转换示例（完整参数见 [功能使用说明](docs/03-功能使用说明.md)）：

```bash
icogen convert logo.png --dry-run -s 16,32,48,64,128,256   # 预演不落盘
icogen convert logo.png --bitmap-format png                # PNG 帧压缩体积
icogen convert ./images/ --recursive --png-sizes 16,32,256 # 批量 + 独立 PNG
icogen convert logo.png --site-assets --site-assets-set minimal  # 精简物料包
icogen convert logo.png -o D:\apps\myapp\app.ico           # 单文件指定输出路径
icogen convert logo.png --trim --trim-margin 0.1            # 裁掉透明边框并保留 10% 余量
icogen compose ./icon-sources -s 16,32,48 -o favicon.ico   # 精确尺寸 PNG 原样合成
```

详细说明见 [部署教程](docs/02-环境部署教程.md)。

## 文档索引

| 文档 | 内容 |
|---|---|
| [01-项目介绍与架构](docs/01-项目介绍与架构.md) | 项目概述、模块结构、分层原则、技术选型 |
| [02-环境部署教程](docs/02-环境部署教程.md) | 安装、配置、启动、对象存储接入 |
| [03-功能使用说明](docs/03-功能使用说明.md) | 桌面版 / 网页版 / 管理台 / CLI 用法 |
| [04-安全设计说明](docs/04-安全设计说明.md) | 安全架构、鉴权、CSRF、路径防护、凭据管理 |
| [05-开发日志](docs/05-开发日志.md) | 缺陷修复、功能新增、架构改进、版本迭代 |
| [06-同类项目调研与借鉴要点](docs/06-同类项目调研与借鉴要点.md) | 同类开源项目调研、筛选过程与借鉴取舍 |
| [07-网页动效设计](docs/07-网页动效设计.md) | 生成器与管理台的反馈时机、时长和减少动态效果适配 |
| [08-网页动效清单](docs/08-网页动效清单.md) | 六类常用动效的适用场景与实现取舍 |

## 版本

版本号统一维护在以下**两处**，升级版本时需同时修改
（其余位置一律导入或从 `/api/health` 动态读取，不得硬编码）：

- `pyproject.toml` → `version`
- `src/icogenerator/__init__.py` → `__version__`

## CI 与发布产物

仓库内置 GitHub Actions：

- `.github/workflows/ci.yml`：push / PR 自动构建 wheel + sdist，运行 CLI、ICO 生成、Web/API 与 Docker 冒烟测试。
- `.github/workflows/release.yml`：推送 `v*` 标签或手动触发时构建并发布：

| 产物 | 内容 |
|---|---|
| Python 包 | `icogenerator-<version>-py3-none-any.whl`、sdist；安装后提供 `icogen` / `icogen-desktop` |
| Windows 包 | `IcoGenerator-<version>-Windows-x64.zip`：桌面版 EXE + `icogen.exe`（CLI / serve） |
| Linux 包 | `IcoGenerator-<version>-Linux-x86_64.tar.gz`：`icogen`（CLI / serve） |
| Docker 镜像 | `ghcr.io/chinayury/icogenerator:<version>`、`:latest` |

> 桌面版与管理台/网页版共享同一服务端包；网页版和管理台是 `icogen serve` 的两个路由，
> 不单独拆包。Windows 可执行文件未签名，首次运行可能触发 SmartScreen 提示。

## 许可与信息

开发者：智维ITMSKY
版权：Copyright (C) 2026 智维ITMSKY
官网：http://www.itmsky.com
许可证：GNU Affero General Public License v3.0 or later（AGPL-3.0-or-later，见 LICENSE）
SPDX-License-Identifier: AGPL-3.0-or-later

> 本程序是自由软件：你可以遵照 GNU Affero 通用公共许可证第3版或后续版本的规定，重新分发和/或修改它。
> 本程序旨在广泛共享，但不提供任何担保；甚至不包含适销性和特定用途适用性的默示保证。详情请参阅 GNU Affero General Public License。
> 如果你修改本程序并通过网络向公众提供服务（SaaS、Web、API等在线服务），你必须向该服务的使用者提供对应修改后的完整源代码。
> 你应当随本程序一同收到 GNU Affero General Public License 的副本；如未收到，详见 <https://www.gnu.org/licenses/>。
