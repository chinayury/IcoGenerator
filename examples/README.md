# 示例素材

本目录只包含项目自行绘制的示例图形，不使用第三方商标或外部图片。

| 文件 | 尺寸 | 用途 |
|---|---|---|
| `logo.png` | 512×512，透明 RGBA | 通用转换、站点物料包示例 |
| `wide.png` | 512×256，透明 RGBA | 非正方形 cover/contain 示例 |
| `icon-sources/16.png` | 16×16 | 精确尺寸合成 |
| `icon-sources/32.png` | 32×32 | 精确尺寸合成 |
| `icon-sources/48.png` | 48×48 | 精确尺寸合成 |

在仓库根目录执行：

```bash
python -m pip install .

icogen convert examples/logo.png --dry-run -s 16,32,48,256
icogen convert examples/wide.png --fit contain --pad-opaque -s 16,32,48
icogen convert examples/logo.png --site-assets --site-assets-set minimal -o ./out
icogen compose examples/icon-sources -s 16,32,48 --dry-run
```

这些图形与项目输出物均遵循 `AGPL-3.0-or-later`。
