# 打包说明

四个入口共用同一个 `icogenerator` 包，CI 产物对应关系：

| 入口 | 产物 |
|---|---|
| 桌面版 GUI | `IcoGenerator-Desktop.exe`（PyInstaller，Windows） |
| 网页版 `/app` | `icogen`（`icogen serve`）/ Docker 镜像 |
| 管理台 `/admin` | 同上 |
| CLI | `icogen`（`icogen convert`）/ Python wheel |

## 本地构建

```bash
# Python 包（wheel + sdist）
python -m pip install build
python -m build

# Windows 桌面版与 CLI（在 Windows 上执行）
# 注意：不安装 ttkthemes，并显式 --exclude-module ttkthemes。
# ttkthemes 为 GPL-3.0-or-later，打进可执行文件会让发布产物不再是纯 MIT。
python -m pip install ".[dnd]" pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed \
  --name IcoGenerator-Desktop \
  --collect-data icogenerator \
  --collect-all tkinterdnd2 \
  --exclude-module ttkthemes \
  --distpath release/windows \
  --workpath build/pyinstaller-desktop \
  packaging/pyinstaller_desktop.py

pyinstaller --noconfirm --clean --onefile --console \
  --name icogen \
  --collect-data icogenerator \
  --exclude-module ttkthemes \
  --distpath release/windows \
  --workpath build/pyinstaller-cli \
  packaging/pyinstaller_cli.py
```

`--collect-data icogenerator` 用于把 `web/`、`assets/` 等包数据打进可执行文件；
`--collect-all tkinterdnd2` 用于带上拖拽所需的 Tcl/Tk 资源。未安装 `tkinterdnd2` 时，
桌面版仍可运行，但拖拽会降级为点击选择文件。

`--exclude-module ttkthemes` 用于保持发布产物的许可一致性：ttkthemes 为 GPL-3.0-or-later，
排除后二进制仅含 MIT 代码。从源码运行并自行安装 ttkthemes 时，桌面版会启用 arc/adapta
现代主题，该本地组合按 GPL-3.0-or-later 处理；未安装则回退内置 clam 主题。
