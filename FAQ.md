# FAQ

## 安装与启动

### `python -m icogenerator` 报 `ModuleNotFoundError`

项目使用 `src` 布局。请先安装项目本身：

```bash
python -m pip install -e .
icogen --version
```

`pip install -r requirements.txt` 只安装依赖，不会安装 `icogenerator` 包。

### Windows 下 `icogen` 不在 PATH

把当前用户 Python 的 `Scripts` 目录加入 PATH，或在该目录中直接运行 `icogen.exe`。虚拟环境需要先激活。

### 桌面拖拽不可用

拖拽依赖可选包 `tkinterdnd2`：

```bash
python -m pip install -e ".[dnd]"
```

未安装时仍可点击“选择文件”。

### SVG 无法输入

SVG 需要可选依赖 `cairosvg` 和系统 Cairo：

```bash
python -m pip install cairosvg
```

未安装时会给出明确提示，可先用设计工具导出 PNG。

## 生成与兼容性

### 多尺寸 ICO 缺少大尺寸

旧版曾因 Pillow 的 ICO 保存行为丢弃大尺寸。当前版本逐目标尺寸渲染后组装，若仍遇到缺失，请提交 Issue 并附上源图与命令。

### 非正方形图片变形

选择 `contain` 保留完整内容并留边，或使用 `cover` 居中裁切。`stretch` 会强制拉伸，仅用于兼容旧行为。

### PNG 帧和 BMP 帧怎么选

默认 BMP 帧兼容性最好；PNG 帧通常体积更小，但旧系统可能不支持。可用 `--bitmap-format png` 对比体积。

### 动图第 8 帧之后为什么还是同一帧

旧版曾最多读取前 8 帧。当前版本默认第 0 帧，负数归一为 0，超出实际帧数取最后一帧。

## 部署与安全

### 图片会上传吗

默认不会。所有结果先写本地；只有管理员显式启用 S3 兼容存储后，上传队列才会发送产物。

### 端口被占用

```bash
icogen serve --port 9000
```

### 管理员令牌在哪里

启动日志会打印管理员令牌，仅保存在内存中，重启后变化。

### 局域网访问要求什么令牌

非回环监听会额外打印独立的“生成令牌”。`/app` 的生成与导出接口使用生成令牌；`/admin` 和管理 API 使用管理员令牌，两者不能混用。可通过 `ICOGEN_API_TOKEN` 固定生成令牌。

### 返回 429 或 507

- 429：请求频率或并发超过限制，可按 `Retry-After` 重试。
- 507：本地产物数量或字节达到配额，请清理旧产物或调整 `security` 配置。

更多部署细节见 [docs/02-环境部署教程.md](docs/02-环境部署教程.md)。
