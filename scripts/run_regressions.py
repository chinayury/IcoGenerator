"""Cross-platform regression checks shared by CI and local development."""

import base64
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image, ImageChops
import icogenerator
from icogenerator.config import AppConfig, SecurityConfig, load_config, save_config
from icogenerator.core.assets import build_site_assets, build_zip_bytes, merge_manifest
from icogenerator.core.errors import IcogenError, ImageTooLargeError, StorageConfigError, StorageError, StorageQuotaError
from icogenerator.core.icons import build_ico, build_ico_bundle, build_ico_from_frames, read_ico_sizes
from icogenerator.core.imaging import decode_image, normalize_to_square, rasterize_svg, resize_for_ico, trim_alpha_border
from icogenerator.core.quality import _audit_frame, quality_hints, visibility_hints
from icogenerator.queue import UploadQueue
from icogenerator.server import IcoGenHandler, IcoGenServer, _is_loopback_host, _parse_bool_field
from icogenerator.storage import ArtifactRecord, LocalStore, atomic_write_export, validate_export_target


def _undefined_names(path: Path) -> list:
    """列出模块里被引用却从未绑定的名字（例如漏写的 import）。"""
    import builtins
    import symtable

    table = symtable.symtable(path.read_text(encoding="utf-8"), str(path), "exec")

    def bound(symbols, *flags) -> set:
        return {
            symbol.get_name() for symbol in symbols
            if any(getattr(symbol, "is_" + flag)() for flag in flags)
        }

    module_bound = bound(table.get_symbols(), "assigned", "imported", "namespace")
    found = set()

    def visit(current, enclosing) -> None:
        for symbol in current.get_symbols():
            name = symbol.get_name()
            if (not symbol.is_referenced() or symbol.is_assigned() or symbol.is_parameter()
                    or symbol.is_imported() or symbol.is_namespace()):
                continue
            if name.startswith("__") and name.endswith("__"):
                continue  # 编译器隐式提供的名字（__class__、__classdict__ 等）
            if hasattr(builtins, name):
                continue
            if symbol.is_free():
                if not any(name in scope for scope in enclosing):
                    found.add(name)
            elif current.get_type() == "module" or symbol.is_global():
                if name not in module_bound:
                    found.add(name)
        scope = bound(current.get_symbols(), "assigned", "parameter", "imported")
        for child in current.get_children():
            visit(child, enclosing + [scope])

    visit(table, [])
    return sorted(found)


# 一次漏写的 import 曾让字符串形式的 frame 字段在三个生成接口上变成 500；
# 这里对全部发布模块做静态兜底，同类问题在回归阶段即失败。
with tempfile.TemporaryDirectory() as tmp:
    leaky = Path(tmp) / "leaky.py"
    leaky.write_text("def parse(value):\n    return re.fullmatch(r'\\d+', value)\n", encoding="utf-8")
    assert _undefined_names(leaky) == ["re"], "undefined-name scanner missed a missing import"
    clean = Path(tmp) / "clean.py"
    clean.write_text(
        "import re\n\n\ndef parse(value):\n    return re.fullmatch(r'\\d+', value) is not None\n\n\n"
        "class Holder:\n    def __init__(self):\n        self.ok = parse\n"
        "        self.total = sum(int(part) for part in re.findall(r'\\d+', 'a1b22'))\n",
        encoding="utf-8",
    )
    assert _undefined_names(clean) == []
_sources = sorted(Path(icogenerator.__file__).parent.rglob("*.py")) + [
    Path(__file__), *sorted((Path(__file__).resolve().parent.parent / "packaging").glob("*.py")),
]
for _source in _sources:
    _undefined = _undefined_names(_source)
    assert not _undefined, f"{_source.name} 引用了未定义的名字：{_undefined}"

result = subprocess.run(
    [sys.executable, "-m", "icogenerator.cli", "convert", "missing.png", "--dry-run", "-s", "16,bad"],
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    encoding="utf-8",
    errors="replace",
)
assert result.returncode == 1, result.stdout
assert "非法尺寸" in result.stdout and "Traceback" not in result.stdout, result.stdout

trim_source = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
trim_source.paste((20, 100, 200, 255), (16, 16, 48, 48))
assert trim_alpha_border(trim_source).size == (32, 32)
assert trim_alpha_border(trim_source, 0.1).size == (40, 40)
assert build_ico(trim_source, [(16, 16), (32, 32)]) == build_ico(trim_source, [(16, 16), (32, 32)], trim=False)
assert build_ico(trim_source, [(16, 16), (32, 32)], trim=True) != build_ico(trim_source, [(16, 16), (32, 32)])
svg_output = io.BytesIO()
Image.new("RGBA", (128, 64), (20, 100, 200, 255)).save(svg_output, format="PNG")
svg_calls = []
def fake_svg2png(**kwargs):
    svg_calls.append(kwargs)
    return svg_output.getvalue()
with patch.dict(sys.modules, {"cairosvg": types.SimpleNamespace(svg2png=fake_svg2png)}):
    rasterized = rasterize_svg(b"<svg viewBox='0 0 128 64'/>", size=64)
assert rasterized.size == (128, 64)
assert svg_calls and svg_calls[0].get("output_width") == 64
assert "output_height" not in svg_calls[0]
site_default = build_site_assets(trim_source, fit_mode="contain", opaque_pad=True)
site_trimmed = build_site_assets(trim_source, fit_mode="contain", opaque_pad=True, trim=True)
assert site_default["apple-touch-icon.png"] != site_trimmed["apple-touch-icon.png"]
svg_source = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" fill="#1464c8"/></svg>'
svg_assets = build_site_assets(trim_source, source_svg=svg_source, asset_base_path="/icons")
svg_manifest = json.loads(svg_assets["manifest.json"])
assert {"src": "/icons/favicon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"} in svg_manifest["icons"]
plain_manifest = json.loads(build_site_assets(trim_source)["manifest.json"])
assert all(icon["type"] != "image/svg+xml" for icon in plain_manifest["icons"])
existing_manifest = json.dumps({"name": "Custom", "icons": [{"src": "favicon.svg", "sizes": "any", "type": "image/svg+xml"}, {"src": "/custom.ico", "sizes": "32x32", "type": "image/x-icon"}]})
merged_manifest = json.loads(merge_manifest(existing_manifest, include_svg=True, asset_base_path="/icons"))
assert any(icon["src"] == "/icons/favicon.svg" for icon in merged_manifest["icons"])
assert any(icon["src"] == "/custom.ico" for icon in merged_manifest["icons"])
assert merged_manifest["name"] == "Custom"
zip_first = build_zip_bytes({"b.txt": b"2", "a.txt": b"1"})
zip_second = build_zip_bytes({"a.txt": b"1", "b.txt": b"2"})
assert zip_first == zip_second
with ZipFile(io.BytesIO(zip_first)) as archive:
    assert archive.namelist() == ["a.txt", "b.txt"]
    assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in archive.infolist())
assert any(hint.code == "tab_invisible_transparent" for hint in visibility_hints(Image.new("RGBA", (32, 32), (0, 0, 0, 0))))
assert any(hint.code == "tab_low_contrast" for hint in visibility_hints(Image.new("RGBA", (32, 32), (255, 255, 255, 255))))
audit_source = Image.new("RGBA", (128, 32), (0, 0, 0, 0))
audit_source.paste((128, 128, 128, 255), (0, 0, 16, 16))
assert visibility_hints(audit_source) == []
audit_ico = build_ico(audit_source, [(32, 32)], fit_mode="cover")
assert any(hint.code == "tab_invisible_transparent" for hint in quality_hints(audit_source, [(32, 32)], audit_ico))
for bitmap_format in ("bmp", "png"):
    for fit_mode in ("cover", "contain", "maskable", "stretch"):
        for padding, trim in ((0.0, False), (0.2, True)):
            options = {
                "bitmap_format": bitmap_format,
                "fit_mode": fit_mode,
                "padding": padding,
                "trim": trim,
                "trim_margin": 0.1 if trim else 0.0,
                "background": (17, 51, 86),
                "opaque_pad": trim,
            }
            generated = build_ico(audit_source, [(16, 16), (32, 32), (48, 48)], **options)
            frame = _audit_frame(generated)
            assert frame is not None and frame.size == (32, 32)
            expected = [hint.code for hint in visibility_hints(frame)]
            actual = [hint.code for hint in quality_hints(audit_source, [(16, 16), (32, 32), (48, 48)], generated) if hint.code.startswith("tab_")]
            assert actual == expected
assert _audit_frame(build_ico(audit_source, [(16, 16), (48, 48)])).size == (16, 16)
assert _audit_frame(build_ico(audit_source, [(16, 16), (256, 256)])).size == (16, 16)
assert _audit_frame(b"not an ico") is None
fallback = lambda data: [hint.code for hint in quality_hints(audit_source, [(32, 32)], data) if hint.code.startswith("tab_")]
assert fallback(None) == fallback(b"not an ico")

frames = {}
for size in (16, 32, 48):
    image = Image.new("RGBA", (size, size))
    for y in range(size):
        for x in range(size):
            image.putpixel((x, y), ((x * 17) % 256, (y * 19) % 256, (x + y) * 7 % 256, 255))
    frames[(size, size)] = image
for bitmap_format in ("bmp", "png"):
    data = build_ico_from_frames(frames, bitmap_format=bitmap_format)
    assert read_ico_sizes(data) == [(16, 16), (32, 32), (48, 48)]
    with Image.open(io.BytesIO(data)) as icon:
        for size in (16, 32, 48):
            decoded = icon.ico.getimage((size, size)).convert("RGBA")
            assert ImageChops.difference(decoded, frames[(size, size)]).getbbox() is None

parity_source = Image.new("RGBA", (129, 65), (0, 0, 0, 0))
for y in range(65):
    for x in range(129):
        if (x // 5 + y // 3) % 2 == 0:
            parity_source.putpixel((x, y), ((x * 13) % 256, (y * 17) % 256, (x + y) * 11 % 256, 255))
parity_sizes = [(16, 16), (32, 32), (48, 48), (256, 256)]
for bitmap_format in ("bmp", "png"):
    for fit_mode in ("cover", "contain", "maskable", "stretch"):
        for padding, trim in ((0.0, False), (0.2, False), (0.0, True), (0.2, True)):
            options = {
                "bitmap_format": bitmap_format,
                "fit_mode": fit_mode,
                "padding": padding,
                "trim": trim,
                "trim_margin": 0.1 if trim else 0.0,
                "background": (17, 51, 86),
                "opaque_pad": trim,
            }
            merged = build_ico(parity_source, parity_sizes, **options)
            standalone = build_ico_bundle(parity_source, parity_sizes, **options)
            assert read_ico_sizes(merged) == parity_sizes
            with Image.open(io.BytesIO(merged)) as icon:
                for size in parity_sizes:
                    merged_frame = icon.ico.getimage(size).convert("RGBA")
                    with Image.open(io.BytesIO(standalone[size])) as single:
                        standalone_frame = single.convert("RGBA")
                    assert ImageChops.difference(merged_frame, standalone_frame).getbbox() is None

for bitmap_format in ("bmp", "png"):
    for size in ((16, 16), (256, 256)):
        square = normalize_to_square(parity_source, mode="contain", background=(1, 2, 3), opaque_pad=True, padding=0.1)
        legacy = io.BytesIO()
        resize_for_ico(square, size).save(legacy, format="ICO", sizes=[size], bitmap_format=bitmap_format)
        current = build_ico(
            parity_source, [size], bitmap_format=bitmap_format, fit_mode="contain",
            background=(1, 2, 3), opaque_pad=True, padding=0.1,
        )
        assert current == legacy.getvalue()

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    store = LocalStore(root)
    def save(index):
        return store.save_bytes(f"icon-{index}".encode(), f"icon-{index}.ico")
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(save, range(80)))
    assert store.stats()["count"] == 80, store.stats()

    valid_record = ArtifactRecord(
        artifact_id="valid", filename="valid.ico", size=0,
        sha256="digest", created_at="2026-12-11T00:00:00+00:00",
    )
    assert ArtifactRecord.from_dict(valid_record.to_dict()) == valid_record
    minimal = {
        "artifact_id": "minimal", "filename": "minimal.ico", "size": 0,
        "sha256": "digest", "created_at": "2026-12-11T00:00:00+00:00",
    }
    parsed = ArtifactRecord.from_dict(minimal)
    assert parsed.upload_attempts == 0 and parsed.sizes == []
    assert ArtifactRecord.from_dict({**minimal, "unknown": "ignored"}) == parsed
    for field in ("artifact_id", "filename", "size", "sha256", "created_at"):
        invalid = dict(minimal)
        del invalid[field]
        try:
            ArtifactRecord.from_dict(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"missing field accepted: {field}")
    for field, value in [
        ("artifact_id", None), ("filename", 1), ("size", True), ("size", -1),
        ("sha256", []), ("created_at", None), ("source_name", 1),
        ("fit_mode", None), ("sizes", "16"), ("sizes", [16]),
        ("upload_status", 1), ("upload_attempts", True),
        ("upload_attempts", -1), ("last_error", []), ("uploaded_at", 1),
        ("object_key", None),
    ]:
        try:
            ArtifactRecord.from_dict({**minimal, field: value})
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid field accepted: {field}={value!r}")
    try:
        ArtifactRecord.from_dict([])
    except ValueError:
        pass
    else:
        raise AssertionError("non-object record accepted")

    mixed_store = LocalStore(root / "mixed-index")
    first = ArtifactRecord(
        artifact_id="first", filename="first.ico", size=1,
        sha256="one", created_at="2026-12-11T00:00:00+00:00",
    )
    second = ArtifactRecord(
        artifact_id="second", filename="second.ico", size=2,
        sha256="two", created_at="2026-12-11T00:00:01+00:00",
    )
    mixed_store.index_path.write_text(json.dumps([
        {"artifact_id": "broken"}, first.to_dict(), 7,
        {**second.to_dict(), "size": "2"}, second.to_dict(),
    ]), encoding="utf-8")
    before = mixed_store.index_path.read_bytes()
    before_mtime = mixed_store.index_path.stat().st_mtime_ns
    assert [r.artifact_id for r in mixed_store._read_index()] == ["first", "second"]
    assert mixed_store.stats()["count"] == 2
    assert mixed_store.index_path.read_bytes() == before
    assert mixed_store.index_path.stat().st_mtime_ns == before_mtime

    added = mixed_store.save_bytes(b"new", "new.ico")
    assert mixed_store.stats()["count"] == 3
    assert mixed_store.get_artifact(first.artifact_id) is not None
    assert mixed_store.get_artifact(added.artifact_id) is not None
    assert mixed_store.update_status(first.artifact_id, upload_status="uploaded") is not None
    assert len(mixed_store.pending_artifacts()) == 2
    assert mixed_store.prune(keep_last=1, dry_run=True)["removed_entries"] == 2

    # prune 预演必须给出与真实清理一致的明细（文件数 / 字节数 / 逐条清单），
    # 且不删除文件、不改写索引；缺失文件按 0 字节列出。
    preview_store = LocalStore(root / "prune-preview")
    oldest = preview_store.save_bytes(b"old", "old.ico")
    middle = preview_store.save_bytes(b"mid" * 10, "mid.ico")
    newest = preview_store.save_bytes(b"new", "new.ico")
    (preview_store.icons_dir / "mid.ico").unlink()
    index_before = preview_store.index_path.read_bytes()
    preview = preview_store.prune(keep_last=1, dry_run=True)
    assert preview["dry_run"] is True and preview["kept"] == 1
    assert preview["removed_entries"] == 2
    assert preview["removed_files"] == 1
    assert preview["freed_bytes"] == len(b"old")
    assert [(item["filename"], item["size"]) for item in preview["removed"]] == [
        ("old.ico", len(b"old")), ("mid.ico", 0),
    ]
    assert preview_store.index_path.read_bytes() == index_before
    assert (preview_store.icons_dir / "old.ico").exists()
    assert (preview_store.icons_dir / "new.ico").exists()
    real = preview_store.prune(keep_last=1, dry_run=False)
    assert real["removed_files"] == 1 and real["freed_bytes"] == len(b"old")
    assert [(item["filename"], item["size"]) for item in real["removed"]] == [
        ("old.ico", len(b"old")), ("mid.ico", 0),
    ]
    assert not (preview_store.icons_dir / "old.ico").exists()
    assert [r.artifact_id for r in preview_store.list_artifacts()] == [newest.artifact_id]
    assert preview_store.get_artifact(oldest.artifact_id) is None
    assert preview_store.get_artifact(middle.artifact_id) is None
    assert mixed_store.delete_artifact(second.artifact_id).artifact_id == "second"
    assert mixed_store.get_artifact(second.artifact_id) is None
    assert all(ArtifactRecord.from_dict(item) for item in json.loads(mixed_store.index_path.read_text(encoding="utf-8")))

    corrupt_store = LocalStore(root / "corrupt-index")
    corrupt_store.index_path.write_text("{bad", encoding="utf-8")
    assert corrupt_store._read_index() == []
    corrupt_store.index_path.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    assert corrupt_store._read_index() == []
    corrupt_store.index_path.write_bytes(b"\xff\xfe\x00not-utf8")
    assert corrupt_store._read_index() == []
    assert len(list(corrupt_store.meta_dir.glob("index.corrupt-*.json"))) >= 1

    # 索引读写失败 ≠ 索引损坏：读不到必须报错中止，绝不能当成空索引后覆盖
    io_store = LocalStore(root / "io-index")
    kept = [io_store.save_bytes(f"keep-{i}".encode(), f"keep-{i}.ico") for i in range(3)]
    index_before = io_store.index_path.read_bytes()
    real_read_text = Path.read_text
    def denied_read_text(self, *args, **kwargs):
        if self.name == "index.json":
            raise PermissionError(13, "simulated sharing violation")
        return real_read_text(self, *args, **kwargs)
    with patch.object(Path, "read_text", denied_read_text):
        for label, action in (
            ("save", lambda: io_store.save_bytes(b"new", "new.ico")),
            ("bundle", lambda: io_store.save_bundle(b"PK\x05\x06new")),
            ("list", lambda: io_store.list_artifacts()),
            ("stats", lambda: io_store.stats()),
            ("pending", lambda: io_store.pending_artifacts()),
            ("get", lambda: io_store.get_artifact(kept[0].artifact_id)),
            ("update", lambda: io_store.update_status(kept[0].artifact_id, upload_status="uploaded")),
            ("prune", lambda: io_store.prune(keep_last=1)),
            ("delete", lambda: io_store.delete_artifact(kept[0].artifact_id)),
        ):
            try:
                action()
            except StorageError as exc:
                assert "元数据索引" in exc.message, (label, exc.message)
            else:
                raise AssertionError(f"index read failure was swallowed by {label}")
    assert io_store.index_path.read_bytes() == index_before
    assert [r.artifact_id for r in io_store.list_artifacts()] == [r.artifact_id for r in reversed(kept)]
    assert len(list(io_store.icons_dir.glob("*.ico"))) == 3
    assert not list(io_store.meta_dir.glob("index.corrupt-*.json"))

    # 登记失败即回滚本次新建的文件；同名同内容的覆盖不误删既有文件
    rollback_store = LocalStore(root / "rollback")
    rollback_store.save_bytes(b"same", "same.ico")
    same_record = rollback_store.save_bytes(b"same", "same.ico")
    assert same_record.filename.startswith("same-") and same_record.filename != "same.ico"
    index_before = rollback_store.index_path.read_bytes()
    with patch.object(LocalStore, "_write_index", side_effect=OSError(28, "simulated disk full")):
        for label, action in (
            ("icon", lambda: rollback_store.save_bytes(b"fresh", "fresh.ico")),
            ("bundle", lambda: rollback_store.save_bundle(b"PK\x05\x06fresh")),
            ("same-content overwrite", lambda: rollback_store.save_bytes(b"same", "same.ico")),
        ):
            try:
                action()
            except StorageError as exc:
                assert "元数据索引" in exc.message, (label, exc.message)
            else:
                raise AssertionError(f"index write failure was swallowed by {label}")
    assert rollback_store.index_path.read_bytes() == index_before
    assert sorted(p.name for p in rollback_store.icons_dir.glob("*")) == sorted(["same.ico", same_record.filename])
    assert not list(rollback_store.bundles_dir.glob("*.zip"))

    # 同一秒内的同名压缩包不得互相覆盖
    collision_store = LocalStore(root / "collision")
    with patch("icogenerator.storage.time.time", return_value=1_800_000_000.0):
        bundles = [
            collision_store.save_bundle(b"PK\x05\x06" + body, base_name="icons")
            for body in (b"one", b"two", b"three")
        ]
        again = collision_store.save_bundle(b"PK\x05\x06one", base_name="icons")
    assert [r.filename for r in bundles] == [
        "icons.zip", "icons-1800000000.zip", "icons-1800000000-2.zip",
    ]
    assert [collision_store.read_artifact_bytes(r.artifact_id) for r in bundles] == [
        b"PK\x05\x06one", b"PK\x05\x06two", b"PK\x05\x06three",
    ]
    assert again.filename == "icons-1800000000-3.zip"
    assert collision_store.stats()["count"] == 4
    assert len(list(collision_store.bundles_dir.glob("*.zip"))) == 4

    # 同内容重复保存：每条记录必须独占一个文件，删除其一不得破坏其余
    shared_store = LocalStore(root / "shared")
    saved = [shared_store.save_bytes(b"same-bytes", "logo.ico") for _ in range(3)]
    assert len({r.filename for r in saved}) == 3, [r.filename for r in saved]
    assert len(list(shared_store.icons_dir.glob("*.ico"))) == 3
    assert all(shared_store.read_artifact_bytes(r.artifact_id) == b"same-bytes" for r in saved)
    shared_store.delete_artifact(saved[0].artifact_id)
    assert [shared_store.read_artifact_bytes(r.artifact_id) for r in saved[1:]] == [
        b"same-bytes", b"same-bytes",
    ]
    assert shared_store.stats()["count"] == 2

    # 批量汇总字节必须等于实际落盘的产物字节（ICO + PNG + 物料包）
    from icogenerator.batch import BatchOptions, convert_batch
    batch_root = root / "batch"
    batch_src = batch_root / "src"
    batch_src.mkdir(parents=True)
    source = batch_src / "logo.png"
    Image.new("RGBA", (256, 256), (10, 20, 30, 255)).save(source)
    batch_store = LocalStore(batch_root / "out")
    batch_result = convert_batch(batch_store, [source], BatchOptions(
        sizes=[(16, 16), (32, 32)], png_sizes=[(64, 64)], site_assets=True,
    ))
    item = batch_result.files[0]
    assert item.ok and item.extra, item
    assert item.produced_bytes > item.size, (item.size, item.produced_bytes)
    on_disk = sum(
        p.stat().st_size
        for folder in (batch_store.icons_dir, batch_store.bundles_dir)
        for p in folder.rglob("*") if p.is_file()
    )
    assert batch_result.total_bytes == on_disk, (batch_result.total_bytes, on_disk)
    # 预演不得写盘，但同样按全部产物累计
    dry_store = LocalStore(batch_root / "dry")
    dry_result = convert_batch(dry_store, [source], BatchOptions(
        sizes=[(16, 16), (32, 32)], png_sizes=[(64, 64)], dry_run=True,
    ))
    assert dry_result.total_bytes == dry_result.files[0].produced_bytes
    assert dry_result.total_bytes > dry_result.files[0].size
    assert not list(dry_store.icons_dir.rglob("*"))

    config = AppConfig()
    config.scheduler.enabled = False
    queue = UploadQueue(store, config)
    calls = []
    queue.upload_pending = lambda **kwargs: calls.append(True)
    stop_event = threading.Event()
    stop_event.wait = lambda _timeout: False
    queue._loop(stop_event)
    assert not calls, "disabled scheduler started an upload round"

    cancel_store = LocalStore(root / "cancel")
    cancel_config = AppConfig()
    cancel_config.storage.enabled = True
    cancel_queue = UploadQueue(cancel_store, cancel_config)
    records = [cancel_store.save_bytes(f"icon-{i}".encode(), f"icon-{i}.ico") for i in range(3)]
    started = threading.Event()
    release = threading.Event()
    uploaded = []
    def blocked_upload(artifact_id):
        uploaded.append(artifact_id)
        if len(uploaded) == 1:
            started.set()
            release.wait(5)
        return {"ok": True, "message": "ok", "object_key": ""}
    cancel_queue.upload_one = blocked_upload
    cancel_event = threading.Event()
    worker = threading.Thread(target=lambda: cancel_queue.upload_pending(cancel_event=cancel_event))
    worker.start()
    assert started.wait(2)
    cancel_event.set()
    release.set()
    worker.join(5)
    assert uploaded == [records[0].artifact_id], uploaded

    manual_calls = []
    cancel_queue.upload_one = lambda artifact_id: manual_calls.append(artifact_id) or {"ok": True, "message": "ok", "object_key": ""}
    cancel_queue.upload_pending()
    assert len(manual_calls) == 3

    lifecycle_queue = UploadQueue(LocalStore(root / "lifecycle"), AppConfig())
    lifecycle_queue.config.scheduler.enabled = True
    lifecycle_started = threading.Event()
    lifecycle_release = threading.Event()
    def blocked_worker():
        lifecycle_started.set()
        lifecycle_release.wait(5)
    old_worker = threading.Thread(target=blocked_worker)
    lifecycle_queue._worker = old_worker
    lifecycle_queue._worker_stop = threading.Event()
    old_worker.start()
    assert lifecycle_started.wait(2)
    lifecycle_queue.stop(timeout=0.01)
    lifecycle_status = lifecycle_queue.status()
    assert lifecycle_status["running"] is False
    assert lifecycle_status["stopping"] is True
    assert lifecycle_status["resume_pending"] is False
    assert lifecycle_queue.start() is False
    assert lifecycle_queue.status()["resume_pending"] is True
    lifecycle_release.set()
    old_worker.join(5)
    assert lifecycle_queue.status()["stopping"] is False
    lifecycle_queue.stop(timeout=0.01)
    assert lifecycle_queue.status()["resume_pending"] is False

    # 重启补偿：stop() 等不到收尾时，启动请求由旧线程退出时接续执行
    def stalled_queue(name):
        stalled = UploadQueue(LocalStore(root / name), AppConfig())
        stalled.config.storage.enabled = True
        stalled.config.scheduler.enabled = True
        entered, release, fired = threading.Event(), threading.Event(), []
        def stalled_upload(cancel_event=None):
            entered.set()
            release.wait(5)
            return {"ok": True, "message": "stalled", "uploaded": 0, "failed": 0}
        stalled.upload_pending = stalled_upload
        stop_event = threading.Event()
        real_wait = stop_event.wait
        def wait_once(timeout=None):
            if not fired:
                fired.append(True)
                return False
            return real_wait(timeout)
        stop_event.wait = wait_once
        thread = threading.Thread(target=lambda: stalled._loop(stop_event), daemon=True)
        stalled._worker, stalled._worker_stop = thread, stop_event
        thread.start()
        assert entered.wait(2)
        return stalled, thread, release

    def wait_until(predicate, timeout=5.0):
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    resumed, thread, release = stalled_queue("resume")
    assert resumed.restart(timeout=0.05) is False
    assert resumed.status()["stopping"] is True
    assert resumed.status()["resume_pending"] is True
    release.set()
    assert wait_until(lambda: resumed.status()["running"]), "restart request was lost after a stop timeout"
    thread.join(5)
    assert resumed.status()["resume_pending"] is False
    resumed.stop()
    assert resumed.status()["running"] is False

    cancelled, thread, release = stalled_queue("resume-cancelled")
    cancelled.restart(timeout=0.05)
    cancelled.stop(timeout=0.01)
    assert cancelled.status()["resume_pending"] is False
    release.set()
    thread.join(5)
    assert cancelled.status()["running"] is False

    disabled, thread, release = stalled_queue("resume-disabled")
    disabled.restart(timeout=0.05)
    disabled.config.scheduler.enabled = False
    release.set()
    thread.join(5)
    assert disabled.status()["running"] is False
    assert disabled.status()["resume_pending"] is False

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    config_path = root / "custom-config.json"
    config = AppConfig(output_dir=str(root / "store"))
    config.storage.enabled = True
    config.storage.endpoint = "https://old.example"
    config.storage.bucket = "old-bucket"
    config.storage.access_key = "old-key"
    config.storage.secret_key = "old-secret"
    config.scheduler.enabled = True
    save_config(config, config_path)
    server = IcoGenServer(config, LocalStore(root / "store"), config_path)

    def handler(payload):
        instance = IcoGenHandler.__new__(IcoGenHandler)
        instance.config = server.config
        instance.queue = server.queue
        instance.config_path = server.config_path
        instance.config_lock = server._config_lock
        instance._read_json = lambda: payload
        instance.responses = []
        instance._send_json = instance.responses.append
        return instance

    rejected = handler({
        "endpoint": "https://new.example",
        "bucket": "",
    })
    try:
        rejected._handle_update_config()
    except StorageConfigError:
        pass
    else:
        raise AssertionError("invalid config update was accepted")
    assert server.config.storage.endpoint == "https://old.example"
    assert server.config.storage.bucket == "old-bucket"
    assert load_config(config_path).storage.endpoint == "https://old.example"

    with patch("icogenerator.server.save_config", side_effect=OSError("disk full")):
        try:
            handler({"endpoint": "https://new.example"})._handle_update_config()
        except OSError:
            pass
        else:
            raise AssertionError("save failure was not propagated")
    assert server.config.storage.endpoint == "https://old.example"

    accepted = handler({
        "endpoint": "https://new.example",
        "bucket": "new-bucket",
        "scheduler_enabled": False,
    })
    accepted._handle_update_config()
    assert accepted.responses[-1]["ok"] is True
    assert server.config.storage.endpoint == "https://new.example"
    assert load_config(config_path).storage.bucket == "new-bucket"
    assert server.queue.status()["running"] is False

    handler({"scheduler_enabled": True})._handle_update_config()
    assert server.queue.status()["running"] is True
    with patch("icogenerator.server.save_config", side_effect=OSError("disk full")):
        try:
            handler({"action": "stop"})._handle_scheduler()
        except OSError:
            pass
        else:
            raise AssertionError("scheduler save failure was not propagated")
    assert server.config.scheduler.enabled is True
    assert server.queue.status()["running"] is True
    server.queue.stop()

    def update_disjoint(index):
        if index == 0:
            handler({"region": "us-east-1"})._handle_update_config()
        else:
            handler({"interval_minutes": 45})._handle_update_config()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(update_disjoint, range(2)))
    assert server.config.storage.region == "us-east-1"
    assert server.config.scheduler.interval_minutes == 45
    assert server.config_path == config_path.resolve()

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    config_path = root / "normalize-config.json"

    valid = AppConfig(output_dir=str(root / "store"))
    valid.port = 9000
    valid.scheduler.interval_minutes = 45
    valid.ui.padding = 0.2
    valid.ui.sizes = ["16", "32"]
    save_config(valid, config_path)
    assert load_config(config_path) == valid

    config_path.write_text(json.dumps({
        "port": "9001",
        "scheduler": {"enabled": "false", "interval_minutes": "46"},
        "ui": {"padding": "0.2", "trim": "yes", "sizes": [16, "32", "16"]},
    }), encoding="utf-8")
    coerced = load_config(config_path)
    assert coerced.port == 9001
    assert coerced.scheduler.enabled is False
    assert coerced.scheduler.interval_minutes == 46
    assert coerced.ui.padding == 0.2
    assert coerced.ui.trim is True
    assert coerced.ui.sizes == ["16", "32"]

    for section in ("storage", "scheduler", "ui"):
        for value in (None, "false", 1, []):
            config_path.write_text(json.dumps({section: value}), encoding="utf-8")
            loaded = load_config(config_path)
            assert isinstance(getattr(loaded, section), type(getattr(valid, section)))
            loaded.validate()
            if section == "scheduler":
                assert loaded.scheduler.enabled is False

    config_path.write_text(json.dumps({
        "port": True,
        "scheduler": {"enabled": True, "interval_minutes": "oops"},
        "storage": {"timeout": "oops"},
        "ui": {"padding": {}, "sizes": 1},
    }), encoding="utf-8")
    invalid_scalars = load_config(config_path)
    assert invalid_scalars.port == 8765
    assert invalid_scalars.scheduler.interval_minutes == 30
    assert invalid_scalars.storage.timeout == 30
    assert invalid_scalars.ui.padding == 0.0
    assert invalid_scalars.ui.sizes == []

    config_path.write_text(json.dumps({
        "port": 70000,
        "storage": {"timeout": 301},
        "scheduler": {"interval_minutes": 0, "batch_size": 1001, "max_retries": -1},
        "ui": {
            "fit_mode": "bad", "bitmap_format": "bad", "site_asset_set": "bad",
            "padding": float("nan"), "trim_margin": float("inf"),
        },
    }), encoding="utf-8")
    invalid_ranges = load_config(config_path)
    assert invalid_ranges.port == 8765
    assert invalid_ranges.storage.timeout == 30
    assert invalid_ranges.scheduler == AppConfig().scheduler
    assert invalid_ranges.ui == AppConfig().ui

    config_path.write_text(json.dumps({
        "ui": {"sizes": [16, "32", {}, -1, 999, "16", "256", "9" * 5000]},
    }), encoding="utf-8")
    assert load_config(config_path).ui.sizes == ["16", "32", "256"]

    config_path.write_text(json.dumps({
        "port": 9000,
        "scheduler": {"enabled": False, "interval_minutes": 45},
        "storage": {"enabled": False, "timeout": 12},
    }), encoding="utf-8")
    with patch.dict(os.environ, {
        "ICOGEN_PORT": "oops",
        "ICOGEN_SCHEDULER_INTERVAL": "oops",
        "ICOGEN_TIMEOUT": "oops",
    }):
        preserved = load_config(config_path)
    assert preserved.port == 9000
    assert preserved.scheduler.interval_minutes == 45
    assert preserved.storage.timeout == 12
    with patch.dict(os.environ, {
        "ICOGEN_PORT": "9001",
        "ICOGEN_SCHEDULER_INTERVAL": "46",
        "ICOGEN_TIMEOUT": "13",
    }):
        overridden = load_config(config_path)
    assert overridden.port == 9001
    assert overridden.scheduler.interval_minutes == 46
    assert overridden.storage.timeout == 13

    config_path.write_text(json.dumps({
        "storage": {
            "enabled": True, "endpoint": "not-a-url", "bucket": "bucket",
            "access_key": "access", "secret_key": "secret",
        },
        "scheduler": "false",
    }), encoding="utf-8")
    before = config_path.read_bytes()
    before_mtime = config_path.stat().st_mtime_ns
    fail_closed = load_config(config_path)
    assert fail_closed.storage.enabled is False
    assert fail_closed.storage.access_key == "access"
    assert fail_closed.storage.secret_key == "secret"
    assert fail_closed.scheduler.enabled is False
    assert config_path.read_bytes() == before
    assert config_path.stat().st_mtime_ns == before_mtime
    fail_closed_queue = UploadQueue(LocalStore(root / "fail-closed"), fail_closed)
    assert fail_closed_queue.start() is False
    fail_closed.validate()

# 配置读取失败不得静默覆盖用户配置；BOM / ANSI 编码必须能正常读取。
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    config_path = root / "encoding-config.json"
    payload = {
        "output_dir": str(root / "输出"),
        "port": 9100,
        "storage": {"endpoint": "https://oss.example", "bucket": "my-bucket"},
    }

    # Windows 记事本「UTF-8 带 BOM」
    config_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    assert load_config(config_path).port == 9100
    # 中文环境 ANSI（GBK）
    config_path.write_bytes(json.dumps(payload, ensure_ascii=False).encode("gb18030"))
    assert load_config(config_path).port == 9100
    assert load_config(config_path).storage.bucket == "my-bucket"
    # 本程序写出的文件始终是不带 BOM 的 UTF-8
    save_config(load_config(config_path), config_path)
    assert not config_path.read_bytes().startswith(b"\xef\xbb\xbf")

    # 读取失败：本次用默认值启动，但保存必须被拒绝，文件保持原样
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    before = config_path.read_bytes()
    real_read_bytes = Path.read_bytes

    def _blocked_read(self, *args, **kwargs):
        if self == config_path:
            raise OSError("文件被占用")
        return real_read_bytes(self, *args, **kwargs)

    with patch.object(Path, "read_bytes", _blocked_read):
        degraded = load_config(config_path)
        assert degraded.port == 8765
        try:
            save_config(degraded, config_path)
        except StorageConfigError as exc:
            assert "拒绝覆盖" in exc.message, exc.message
        else:
            raise AssertionError("save overwrote a config that could not be read")
    assert config_path.read_bytes() == before

    # 内容真损坏：先备份原文，再允许用默认值覆盖
    config_path.write_text("{ broken json", encoding="utf-8")
    broken = load_config(config_path)
    assert broken.port == 8765
    backups = list(root.glob("encoding-config.corrupt-*.json"))
    assert len(backups) == 1, backups
    assert backups[0].read_text(encoding="utf-8") == "{ broken json"
    save_config(broken, config_path)
    assert json.loads(config_path.read_text(encoding="utf-8"))["port"] == 8765

# Security configuration and host classification.
security = SecurityConfig(
    rate_limit_per_minute=12,
    max_concurrent_generations=3,
    max_artifacts=10,
    max_storage_bytes=2 * 1024 * 1024,
)
security.validate()
for field, value in (
    ("rate_limit_per_minute", 0),
    ("max_concurrent_generations", 0),
    ("max_artifacts", True),
    ("max_storage_bytes", 1024),
):
    invalid = SecurityConfig(**{field: value})
    try:
        invalid.validate()
    except StorageConfigError:
        pass
    else:
        raise AssertionError(f"invalid security config accepted: {field}")
assert _is_loopback_host("127.0.0.1")
assert _is_loopback_host("127.0.0.2")
assert _is_loopback_host("::1")
assert not _is_loopback_host("0.0.0.0")
assert not _is_loopback_host("192.168.1.10")
assert _parse_bool_field({}, "enabled", False) is False
assert _parse_bool_field({"enabled": "false"}, "enabled", True) is False
assert _parse_bool_field({"enabled": "ON"}, "enabled", False) is True
for value in ("maybe", 2, [], {}, None):
    try:
        _parse_bool_field({"enabled": value}, "enabled")
    except IcogenError:
        pass
    else:
        raise AssertionError(f"invalid boolean accepted: {value!r}")

# Storage quota is checked before writing a new file.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    quota_store = LocalStore(root / "count", max_artifacts=1, max_storage_bytes=1024 * 1024)
    quota_store.save_bytes(b"one", "one.ico")
    try:
        quota_store.save_bytes(b"two", "two.ico")
    except StorageQuotaError:
        pass
    else:
        raise AssertionError("artifact count quota was not enforced")
    assert quota_store.stats()["count"] == 1
    assert not (quota_store.icons_dir / "two.ico").exists()

    byte_store = LocalStore(root / "bytes", max_artifacts=10, max_storage_bytes=3)
    byte_store.save_bytes(b"ab", "ab.ico")
    try:
        byte_store.save_bytes(b"cd", "cd.ico")
    except StorageQuotaError:
        pass
    else:
        raise AssertionError("storage byte quota was not enforced")
    assert byte_store.stats()["count"] == 1

# Explicit exports are atomic, type-safe, and cannot overwrite their source.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    ico_magic = b"\x00\x00\x01\x00"
    zip_magics = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")

    ico_target = root / "nested" / "export.ico"
    atomic_write_export(ico_target, ico_magic + b"first", kind="ico")
    assert ico_target.read_bytes() == ico_magic + b"first"
    atomic_write_export(ico_target, ico_magic + b"second", kind="ico")
    assert ico_target.read_bytes() == ico_magic + b"second"

    for index, magic in enumerate(zip_magics):
        zip_target = root / f"export-{index}.zip"
        zip_target.write_bytes(magic + b"old")
        atomic_write_export(zip_target, magic + b"new", kind="zip")
        assert zip_target.read_bytes() == magic + b"new"

    for kind, existing in (
        ("ico", b"\x89PNG\r\n\x1a\nrest"),
        ("ico", b"PK\x03\x04zip"),
        ("ico", b"plain text"),
        ("ico", b""),
        ("ico", b"\x00\x00"),
        ("zip", ico_magic + b"ico"),
        ("zip", b"plain text"),
        ("zip", b""),
    ):
        target = root / f"wrong-{kind}.bin"
        target.write_bytes(existing)
        before = target.read_bytes()
        before_mtime = target.stat().st_mtime_ns
        try:
            atomic_write_export(target, (ico_magic if kind == "ico" else zip_magics[0]) + b"new", kind=kind)
        except StorageError:
            pass
        else:
            raise AssertionError(f"wrong target signature accepted: {kind} {existing!r}")
        assert target.read_bytes() == before
        assert target.stat().st_mtime_ns == before_mtime

    source = root / "source.ico"
    source.write_bytes(ico_magic + b"source")
    for target in (source, root / "nested" / ".." / "source.ico"):
        try:
            atomic_write_export(target, ico_magic + b"new", kind="ico", source_paths=[source])
        except StorageError:
            pass
        else:
            raise AssertionError("source-equals-target export was accepted")
    assert source.read_bytes() == ico_magic + b"source"

    try:
        link = root / "source-link.ico"
        link.symlink_to(source)
    except OSError:
        link = None
    if link is not None:
        try:
            atomic_write_export(link, ico_magic + b"new", kind="ico", source_paths=[source])
        except StorageError:
            pass
        else:
            raise AssertionError("symlink source-equals-target export was accepted")

        underlying = root / "underlying.ico"
        underlying.write_bytes(ico_magic + b"underlying")
        export_link = root / "export-link.ico"
        try:
            export_link.symlink_to(underlying)
        except OSError:
            export_link = None
        if export_link is not None:
            atomic_write_export(export_link, ico_magic + b"replacement", kind="ico")
            assert export_link.read_bytes() == ico_magic + b"replacement"
            assert underlying.read_bytes() == ico_magic + b"underlying"

    try:
        atomic_write_export(root, ico_magic + b"new", kind="ico")
    except StorageError:
        pass
    else:
        raise AssertionError("directory export target was accepted")

    old_target = root / "old.ico"
    old_target.write_bytes(ico_magic + b"old")
    with patch("icogenerator.storage.os.replace", side_effect=OSError("replace failed")):
        try:
            atomic_write_export(old_target, ico_magic + b"new", kind="ico")
        except OSError:
            pass
        else:
            raise AssertionError("replace failure was not propagated")
    assert old_target.read_bytes() == ico_magic + b"old"
    assert not list(root.glob(".tmp-*.part"))

    invalid_target = root / "invalid.ico"
    try:
        atomic_write_export(invalid_target, b"not an ico", kind="ico")
    except StorageError:
        pass
    else:
        raise AssertionError("invalid outgoing ICO was accepted")
    assert not invalid_target.exists()

    cli_source = root / "cli-source.ico"
    Image.new("RGBA", (32, 32), (1, 2, 3, 255)).save(cli_source, format="ICO")
    cli_before = cli_source.read_bytes()
    cli_config = root / "cli-config.json"
    cli_output = root / "cli-output"
    cli_config.write_text(json.dumps({"output_dir": str(cli_output)}), encoding="utf-8")
    cli_env = os.environ.copy()
    result = subprocess.run(
        [sys.executable, "-m", "icogenerator.cli", "--config", str(cli_config),
         "convert", str(cli_source), "-o", str(cli_source), "-s", "16,32"],
        cwd=Path(__file__).resolve().parents[1], env=cli_env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    assert result.returncode == 1, result.stdout
    assert "源文件与目标文件相同" in result.stdout and "Traceback" not in result.stdout, result.stdout
    assert cli_source.read_bytes() == cli_before
    assert not (cli_output / ".icogen" / "index.json").exists()

    fake_target = root / "fake.ico"
    fake_target.write_bytes(b"\x89PNG\r\n\x1a\nnot an ico")
    result = subprocess.run(
        [sys.executable, "-m", "icogenerator.cli", "--config", str(cli_config),
         "convert", str(cli_source), "-o", str(fake_target), "-s", "16,32"],
        cwd=Path(__file__).resolve().parents[1], env=cli_env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    assert result.returncode == 1 and "不是有效的 ICO" in result.stdout, result.stdout
    assert fake_target.read_bytes() == b"\x89PNG\r\n\x1a\nnot an ico"

    frames_dir = root / "frames"
    frames_dir.mkdir()
    for size in (16, 32):
        Image.new("RGBA", (size, size), (size, 0, 0, 255)).save(frames_dir / f"{size}.png")
    composed = root / "composed.ico"
    result = subprocess.run(
        [sys.executable, "-m", "icogenerator.cli", "--config", str(cli_config),
         "compose", str(frames_dir), "-s", "16,32", "-o", str(composed)],
        cwd=Path(__file__).resolve().parents[1], env=cli_env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    assert result.returncode == 0, result.stdout
    assert read_ico_sizes(composed.read_bytes()) == [(16, 16), (32, 32)]

# SVG preflight preserves aspect ratio while bounding the longest edge.
svg_calls = []
def fake_vertical_svg(**kwargs):
    svg_calls.append(kwargs)
    width = int(kwargs["output_width"])
    height = width * 2
    buffer = io.BytesIO()
    Image.new("RGBA", (width, height), (1, 2, 3, 255)).save(buffer, format="PNG")
    return buffer.getvalue()
with patch.dict(sys.modules, {"cairosvg": types.SimpleNamespace(svg2png=fake_vertical_svg)}):
    vertical = rasterize_svg(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 2"/>',
        size=1024,
    )
assert vertical.size == (512, 1024)
assert svg_calls[-1]["output_width"] == 512
for invalid_size in (0, True, 9000):
    try:
        rasterize_svg(b"<svg/>", size=invalid_size)
    except ImageTooLargeError:
        pass
    else:
        raise AssertionError(f"invalid SVG raster size accepted: {invalid_size}")

# Animated frame selection is no longer silently capped at eight frames.
frames = [Image.new("RGB", (8, 8), (index * 20, 0, 0)) for index in range(10)]
gif_buffer = io.BytesIO()
frames[0].save(
    gif_buffer, format="GIF", save_all=True, append_images=frames[1:],
    duration=100, loop=0,
)
for frame_index in (7, 8, 9, 99, -1):
    decoded = decode_image(gif_buffer.getvalue(), filename="animated.gif", frame=frame_index).convert("RGB")
    expected = 0 if frame_index < 0 else min(frame_index, 9)
    assert decoded.getpixel((0, 0))[0] == expected * 20


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(opener, origin, path, payload=None, token=None):
    headers = {"Origin": origin}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(origin + path, data=data, headers=headers)
    try:
        with opener.open(request, timeout=20) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
source = Image.new("RGBA", (80, 40), (0, 0, 0, 0))
source.paste((20, 100, 200, 255), (16, 8, 64, 32))
source_buffer = io.BytesIO()
source.save(source_buffer, format="PNG")
generate_payload = {
    "image_base64": base64.b64encode(source_buffer.getvalue()).decode("ascii"),
    "sizes": [16, 32],
    "fit_mode": "contain",
    "padding": 0.2,
    "trim": "false",
    "opaque_pad": "false",
    "include_maskable": False,
}

# Loopback keeps the historical no-token generation flow and returns authoritative previews.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    config = AppConfig(output_dir=str(root / "store"), host="127.0.0.1", port=_free_port())
    server = IcoGenServer(config, LocalStore(root / "store"))
    _, port = server.start()
    origin = f"http://127.0.0.1:{port}"
    try:
        status, body = _http_json(opener, origin, "/api/health")
        assert status == 200 and json.loads(body)["generation_auth_required"] is False
        status, body = _http_json(opener, origin, "/api/generate", generate_payload)
        assert status == 200, body[:200]
        generated = json.loads(body)
        assert set(generated["previews"]) == {"16x16", "32x32"}
        assert generated["maskable_preview"] is None
        with Image.open(io.BytesIO(base64.b64decode(generated["ico_base64"]))) as icon:
            for key, data_url in generated["previews"].items():
                size = int(key.split("x")[0])
                preview = Image.open(io.BytesIO(base64.b64decode(data_url.split(",", 1)[1]))).convert("RGBA")
                actual = icon.ico.getimage((size, size)).convert("RGBA")
                assert ImageChops.difference(preview, actual).getbbox() is None
        status, _ = _http_json(opener, origin, "/api/generate", {**generate_payload, "trim": "maybe"})
        assert status == 400

        # 动图帧号以字符串传入时走同一解析分支；三个生成接口都不得因解析失败变成 500
        animation_frames = [
            Image.new("RGB", (48, 24), color) for color in ((255, 0, 0), (0, 0, 255))
        ]
        animation = io.BytesIO()
        animation_frames[0].save(
            animation, format="GIF", save_all=True, append_images=animation_frames[1:],
            duration=100, loop=0,
        )
        animated_payload = {
            **generate_payload,
            "image_base64": base64.b64encode(animation.getvalue()).decode("ascii"),
            "sizes": [32],
            "fit_mode": "cover",
            "padding": 0,
        }
        red, blue = (255, 0, 0, 255), (0, 0, 255, 255)
        def frame_pixel(ico_bytes):
            with Image.open(io.BytesIO(ico_bytes)) as icon:
                return icon.ico.getimage((32, 32)).convert("RGBA").getpixel((16, 16))
        for text, expected in (("0", red), (" 1 ", blue), ("+1", blue), ("-3", red), ("9", blue)):
            status, body = _http_json(opener, origin, "/api/generate", {**animated_payload, "frame": text})
            assert status == 200, (text, body[:200])
            assert frame_pixel(base64.b64decode(json.loads(body)["ico_base64"])) == expected, text
        status, body = _http_json(opener, origin, "/api/generate", {**animated_payload, "frame": 1})
        assert json.loads(body)["ico_base64"] == json.loads(
            _http_json(opener, origin, "/api/generate", {**animated_payload, "frame": "1"})[1]
        )["ico_base64"]
        status, body = _http_json(opener, origin, "/api/bundle", {**animated_payload, "frame": "1"})
        assert status == 200 and body[:2] == b"PK", body[:200]
        with ZipFile(io.BytesIO(body)) as archive:
            assert frame_pixel(archive.read("icon_32x32.ico")) == blue
        status, body = _http_json(opener, origin, "/api/site-assets", {**animated_payload, "frame": "1"})
        assert status == 200 and body[:2] == b"PK", body[:200]
        with ZipFile(io.BytesIO(body)) as archive:
            assert frame_pixel(archive.read("favicon.ico")) == blue
        for route in ("/api/generate", "/api/bundle", "/api/site-assets"):
            for bad in ("abc", "1.5", ""):
                status, body = _http_json(opener, origin, route, {**animated_payload, "frame": bad})
                assert status == 400 and b"frame" in body, (route, bad, status, body[:200])

        # 管理接口 /api/upload/pending：畸形 limit 回落默认批量，不得变成 500
        for bad_limit in ("abc", {"bad": 1}, [1], "1.5", -5):
            status, body = _http_json(
                opener, origin, "/api/upload/pending", {"limit": bad_limit}, server.admin_token,
            )
            assert status == 200, (bad_limit, status, body[:200])
            assert json.loads(body)["uploaded"] == 0
        status, body = _http_json(
            opener, origin, "/api/upload/pending", {"limit": "1"}, server.admin_token,
        )
        assert status == 200, (status, body[:200])
        assert _http_json(
            opener, origin, "/api/upload/pending", {"limit": "abc"},
        )[0] == 401
    finally:
        server.stop()

# Remote mode requires a separate generation token and enforces rate/quota limits.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    config = AppConfig(output_dir=str(root / "store"), host="0.0.0.0", port=_free_port())
    config.security.rate_limit_per_minute = 2
    config.security.max_concurrent_generations = 1
    config.security.max_artifacts = 1
    with patch.dict(os.environ, {"ICOGEN_API_TOKEN": "test-generation-token"}):
        server = IcoGenServer(config, LocalStore(root / "store"))
    assert server.generation_token == "test-generation-token"
    _, port = server.start()
    origin = f"http://127.0.0.1:{port}"
    try:
        status, body = _http_json(opener, origin, "/api/health")
        assert status == 200 and json.loads(body)["generation_auth_required"] is True
        assert _http_json(opener, origin, "/api/generate", generate_payload)[0] == 401
        assert _http_json(opener, origin, "/api/generate", generate_payload, "wrong")[0] == 401
        assert _http_json(opener, origin, "/api/generate", generate_payload, "test-generation-token")[0] == 200
        assert _http_json(opener, origin, "/api/generate", generate_payload, "test-generation-token")[0] == 507
        assert _http_json(opener, origin, "/api/generate", generate_payload, "test-generation-token")[0] == 429
        assert _http_json(opener, origin, "/api/config", {}, "test-generation-token")[0] == 401
    finally:
        server.stop()

print("robustness regressions passed")
