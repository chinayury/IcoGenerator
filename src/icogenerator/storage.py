"""本地存储层。

本模块是生成结果的**真相源**：所有 ICO 先落本地，再由上传队列异步推送。
即使对象存储未配置或上传失败，本地文件始终完整可用。

安全修复点：
- 文件名净化，杜绝 ``../`` 路径穿越写入任意目录；
- 原子写入（临时文件 + replace），避免写到一半产生损坏 ICO；
- 路径逃逸检查：任何解析后越出根目录的路径直接拒绝。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence

from .core.errors import StorageError, StorageQuotaError

LOGGER = logging.getLogger(__name__)

# 允许的扩展名白名单：任何非白名单扩展一律拒绝，防止写出可执行文件
ALLOWED_EXTENSIONS = (".ico", ".png", ".zip", ".json")

# 记录上限，防止元数据文件无限膨胀
MAX_METADATA_ENTRIES = 5000


def sanitize_filename(name: str, *, default: str = "icon.ico") -> str:
    """净化文件名，阻断路径穿越。

    旧版 ``download_all`` 直接用 ``os.path.join(temp_dir, filename)`` 拼接，
    filename 若可控即可写出目录外。净化后只保留安全字符。

    Args:
        name: 原始文件名。
        default: 净化后为空时使用的默认名。

    Returns:
        仅含 ``[A-Za-z0-9._-]`` 的文件名（不含目录分隔符）。
    """
    # 先截断目录部分：兼容 Windows 的 \ 与 POSIX 的 /
    base = os.path.basename(str(name).replace("\\", "/")).strip()

    # 去掉控制字符与路径分隔符
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)
    base = base.replace("/", "_").replace("\\", "_")

    # 只保留安全字符，其余替换为下划线
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)

    # 防止 "." / ".." 这类特殊名
    if base in ("", ".", ".."):
        base = default

    # 保留扩展名白名单
    stem, ext = os.path.splitext(base)
    if ext.lower() not in ALLOWED_EXTENSIONS:
        ext = ".ico" if default.endswith(".ico") else ""
    if not stem:
        stem = default.rsplit(".", 1)[0] or "icon"

    # 长度限制（兼容 Windows MAX_PATH 与常见文件系统限制）
    stem = stem[:80]
    return f"{stem}{ext}"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """原子写入字节：先写同目录临时文件，再 replace。

    避免进程崩溃/磁盘满时留下半截 ICO 文件。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".part")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            # 确保数据真正落盘，降低 replace 后文件损坏概率
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_EXPORT_SIGNATURES: Dict[str, tuple[bytes, ...]] = {
    "ico": (b"\x00\x00\x01\x00",),
    "zip": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
}


def validate_export_target(
    path: Path | str,
    *,
    kind: Literal["ico", "zip"],
    source_paths: Sequence[Path | str] = (),
) -> Path:
    """校验显式导出目标，拒绝覆盖源文件或错误类型文件。"""
    signatures = _EXPORT_SIGNATURES.get(kind)
    if signatures is None:
        raise StorageError(f"不支持的导出类型：{kind}")

    target = Path(path).expanduser().absolute()
    target_resolved = target.resolve(strict=False)
    for source in source_paths:
        source_path = Path(source).expanduser().resolve(strict=False)
        if source_path == target_resolved:
            raise StorageError("源文件与目标文件相同，拒绝覆盖源文件")
        if source_path.exists() and target.exists():
            try:
                same = os.path.samefile(source_path, target)
            except OSError as exc:
                raise StorageError("无法比较源文件与目标路径，已拒绝导出") from exc
            if same:
                raise StorageError("源文件与目标文件相同，拒绝覆盖源文件")

    if target.exists():
        if not target.is_file():
            raise StorageError("导出目标是目录或非普通文件")
        try:
            with target.open("rb") as handle:
                signature = handle.read(4)
        except OSError as exc:
            raise StorageError(f"无法读取导出目标：{target.name}（{exc}）") from exc
        if signature not in signatures:
            label = "ICO" if kind == "ico" else "ZIP"
            raise StorageError(
                f"目标文件不是有效的 {label}，拒绝覆盖",
                hint="请选择新的文件名，或确认目标文件类型正确",
            )
    return target


def atomic_write_export(
    path: Path | str,
    data: bytes,
    *,
    kind: Literal["ico", "zip"],
    source_paths: Sequence[Path | str] = (),
) -> None:
    """校验目标后原子写入显式导出文件。"""
    target = validate_export_target(path, kind=kind, source_paths=source_paths)
    signatures = _EXPORT_SIGNATURES[kind]
    if data[:4] not in signatures:
        label = "ICO" if kind == "ico" else "ZIP"
        raise StorageError(f"待写入数据不是有效的 {label}")
    _atomic_write_bytes(target, data)


def _synchronized(method):
    """保护单个 LocalStore 实例内的元数据读改写事务。"""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


@dataclass
class ArtifactRecord:
    """单个生成产物的元数据。"""

    artifact_id: str
    filename: str
    size: int
    sha256: str
    created_at: str
    source_name: str = ""
    fit_mode: str = "cover"
    sizes: List[str] = field(default_factory=list)
    # 上传状态：pending / uploaded / failed / disabled
    upload_status: str = "pending"
    upload_attempts: int = 0
    last_error: str = ""
    uploaded_at: str = ""
    object_key: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ArtifactRecord":
        """从索引字典构造记录，非法输入统一抛 ``ValueError``。"""
        if not isinstance(data, dict):
            raise ValueError("元数据记录必须是对象")
        required = ("artifact_id", "filename", "size", "sha256", "created_at")
        missing = [name for name in required if name not in data]
        if missing:
            raise ValueError("元数据记录缺少必填字段：" + "、".join(missing))

        known = set(cls.__dataclass_fields__)  # noqa: SLF001 - dataclass 内部约定
        kwargs = {key: value for key, value in data.items() if key in known}
        for name in ("artifact_id", "filename", "sha256", "created_at"):
            if not isinstance(kwargs[name], str):
                raise ValueError(f"元数据字段 {name} 必须是字符串")
        if (
            isinstance(kwargs["size"], bool)
            or not isinstance(kwargs["size"], int)
            or kwargs["size"] < 0
        ):
            raise ValueError("元数据字段 size 必须是非负整数")

        for name in ("source_name", "fit_mode", "upload_status", "last_error", "uploaded_at", "object_key"):
            if name in kwargs and not isinstance(kwargs[name], str):
                raise ValueError(f"元数据字段 {name} 必须是字符串")
        if "sizes" in kwargs and (
            not isinstance(kwargs["sizes"], list)
            or any(not isinstance(size, str) for size in kwargs["sizes"])
        ):
            raise ValueError("元数据字段 sizes 必须是字符串数组")
        if "upload_attempts" in kwargs and (
            isinstance(kwargs["upload_attempts"], bool)
            or not isinstance(kwargs["upload_attempts"], int)
            or kwargs["upload_attempts"] < 0
        ):
            raise ValueError("元数据字段 upload_attempts 必须是非负整数")
        return cls(**kwargs)


class LocalStore:
    """本地制品仓库。

    目录结构::

        <root>/
            icons/      生成的 ICO / PNG
            bundles/    打包的 ZIP
            .icogen/    元数据（index.json）
    """

    def __init__(self, root: Path | str, *, max_artifacts: int | None = None,
                 max_storage_bytes: int | None = None):
        self.root = Path(root).expanduser().resolve()
        self.icons_dir = self.root / "icons"
        self.bundles_dir = self.root / "bundles"
        self.meta_dir = self.root / ".icogen"
        self.index_path = self.meta_dir / "index.json"
        self.max_artifacts = max_artifacts
        self.max_storage_bytes = max_storage_bytes
        self._lock = threading.RLock()
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        """创建目录结构；权限不足时抛出可读错误而非裸 PermissionError。"""
        try:
            for directory in (self.icons_dir, self.bundles_dir, self.meta_dir):
                directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(
                f"无法初始化本地存储目录：{self.root}（{exc}）",
                hint="请更换 output_dir 或检查目录权限",
            ) from exc

    def _safe_path(self, base: Path, filename: str) -> Path:
        """把文件名解析为 base 下的绝对路径，并阻止越界。

        这是路径穿越的最后一道防线：即便 sanitize_filename 被绕过，
        解析后的路径不位于 base 之内就拒绝。
        """
        safe_name = sanitize_filename(filename)
        candidate = (base / safe_name).resolve()
        try:
            candidate.relative_to(base.resolve())
        except ValueError as exc:
            LOGGER.warning("拒绝越界路径访问：%s", filename)
            raise StorageError(f"非法的文件路径：{filename}") from exc
        return candidate

    # ---------------- 元数据 ----------------

    @_synchronized
    def _read_index(self) -> List[ArtifactRecord]:
        """读取全部元数据记录。

        内容损坏（非法 JSON / 非数组 / 非 UTF-8）沿用历史行为：备份后重建。
        读写失败（权限、文件被占用、磁盘故障）则抛 ``StorageError``——读不到
        不等于没有记录，返回空列表会让随后的写入用单条记录覆盖整个索引，
        已有产物全部失联。
        """
        try:
            if not self.index_path.exists():
                return []
            raw = self.index_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            return self._rebuild_corrupt_index(exc)
        except OSError as exc:
            raise StorageError(
                f"无法读取元数据索引（{exc}）",
                hint="请检查输出目录的访问权限与磁盘状态后重试；索引文件未被改动",
            ) from exc

        try:
            data = json.loads(raw) if raw.strip() else []
            if not isinstance(data, list):
                raise ValueError("元数据格式错误")
        except ValueError as exc:
            return self._rebuild_corrupt_index(exc)

        records: List[ArtifactRecord] = []
        invalid = 0
        for item in data:
            try:
                records.append(ArtifactRecord.from_dict(item))
            except (TypeError, ValueError) as exc:
                invalid += 1
                LOGGER.warning("跳过畸形元数据记录：%s", exc)
        if invalid:
            LOGGER.warning("元数据索引包含 %d 条非法记录，已跳过", invalid)
        return records

    def _rebuild_corrupt_index(self, exc: Exception) -> List[ArtifactRecord]:
        """元数据内容损坏不应阻断使用：备份原文件后从空索引继续。"""
        LOGGER.error("元数据损坏，已备份并重建：%s", exc)
        try:
            if self.index_path.exists():
                shutil.copy2(
                    self.index_path,
                    self.meta_dir / f"index.corrupt-{int(time.time())}.json",
                )
        except OSError:
            pass
        return []

    @_synchronized
    def _write_index(self, records: List[ArtifactRecord]) -> None:
        # 控制文件体积：保留最近 N 条
        trimmed = records[-MAX_METADATA_ENTRIES:]
        payload = json.dumps([r.to_dict() for r in trimmed], indent=2, ensure_ascii=False)
        try:
            _atomic_write_bytes(self.index_path, payload.encode("utf-8"))
        except OSError as exc:
            raise StorageError(
                f"无法写入元数据索引（{exc}）",
                hint="请检查磁盘剩余空间与输出目录权限后重试",
            ) from exc

    def _register(
        self, record: ArtifactRecord, written: Path, *, created: bool
    ) -> ArtifactRecord:
        """把刚落盘的产物登记进索引；登记失败即回滚本次新建的文件。

        产物文件与元数据必须同生同灭：只写文件不登记会留下不计配额、
        管理台也看不到的失联文件。``created=False`` 表示覆盖了同名同内容的
        既有文件（可能有其他记录指向它），此时保留文件不动。
        """
        try:
            records = self._read_index()
            records.append(record)
            self._write_index(records)
        except (OSError, StorageError) as exc:
            if created:
                try:
                    written.unlink(missing_ok=True)
                except OSError:
                    LOGGER.error("回滚产物文件失败，已留下未登记文件：%s", written)
            message = exc.message if isinstance(exc, StorageError) else f"无法写入元数据索引（{exc}）"
            outcome = f"已回滚 {written.name}" if created else f"{written.name} 按原内容保留"
            raise StorageError(
                f"{message}；{outcome}",
                hint="本次产物未登记，原有记录未被改动；请检查磁盘空间或目录权限后重试",
            ) from exc
        LOGGER.info("已保存制品 %s (%d 字节)", record.filename, record.size)
        return record

    def _serial_target(self, target: Path) -> Path:
        """为一个已被占用的路径追加序号，直到找到空位。

        供图标与压缩包共用：保证「一条记录对应一个文件」，删除任一记录
        不会连带破坏其他记录。序号上限防止极端情况下无限循环。
        """
        stem, ext = target.stem, target.suffix
        serial = 1
        candidate = target
        while candidate.exists():
            serial += 1
            if serial > 1000:
                raise StorageError(
                    f"无法为产物分配不重复的文件名：{target.name}",
                    hint="请更换文件名，或清理输出目录下的同名文件后重试",
                )
            candidate = self._safe_path(target.parent, f"{stem}-{serial}{ext}")
        return candidate

    def _bundle_target(self, name: str) -> Path:
        """为压缩包挑一个不与现有文件重名的落盘路径。

        历史行为：同名时追加秒级时间戳。同一秒内再次碰撞（批量转换、并发
        请求）时旧实现会覆盖上一个包，这里改为继续追加序号。
        """
        target = self._safe_path(self.bundles_dir, name)
        if not target.exists():
            return target
        stem, ext = target.stem, target.suffix
        return self._serial_target(
            self._safe_path(self.bundles_dir, f"{stem}-{int(time.time())}{ext}")
        )

    @_synchronized
    def _check_capacity(self, incoming_bytes: int) -> None:
        """在写文件前检查数量与字节配额。"""
        if self.max_artifacts is None and self.max_storage_bytes is None:
            return
        records = self._read_index()
        if self.max_artifacts is not None and len(records) >= self.max_artifacts:
            raise StorageQuotaError(
                f"本地产物数量已达配额 {self.max_artifacts}",
                hint="请先清理旧产物或调整 security.max_artifacts",
            )
        if self.max_storage_bytes is not None:
            total = sum(record.size for record in records)
            if total + incoming_bytes > self.max_storage_bytes:
                raise StorageQuotaError(
                    "本地存储空间已达配额",
                    hint="请先清理旧产物或调整 security.max_storage_bytes",
                )

    # ---------------- 写入 ----------------

    @_synchronized
    def save_bytes(
        self,
        data: bytes,
        filename: str,
        *,
        source_name: str = "",
        fit_mode: str = "cover",
        sizes: Optional[List[str]] = None,
    ) -> ArtifactRecord:
        """保存一个产物并登记元数据。

        Args:
            data: 文件内容。
            filename: 期望文件名（会被净化）。
            source_name: 源图文件名，仅作记录。
            fit_mode: 适配模式记录。
            sizes: 包含的尺寸列表记录。

        Returns:
            产物记录。

        Raises:
            StorageError: 写入失败或内容为空。
        """
        if not data:
            raise StorageError("拒绝保存空文件", hint="生成结果异常，请重新生成")

        safe_name = sanitize_filename(filename)
        target = self._safe_path(self.icons_dir, safe_name)

        # 同名冲突：追加短哈希，避免静默覆盖用户先前结果
        if target.exists():
            stem, ext = target.stem, target.suffix
            digest = hashlib.sha256(data).hexdigest()[:8]
            target = self._safe_path(self.icons_dir, f"{stem}-{digest}{ext}")

        # 哈希后缀也已被占用（同内容第三次保存）：不能再复用同一个文件——
        # 多条记录指向一个文件时，删除其中一条会把其余记录的文件一并删掉。
        # 与压缩包一致，追加序号保证「一条记录对应一个文件」。
        if target.exists():
            target = self._serial_target(target)

        created = not target.exists()
        self._check_capacity(len(data))
        try:
            _atomic_write_bytes(target, data)
        except OSError as exc:
            raise StorageError(f"写入文件失败：{target.name}（{exc}）") from exc

        record = ArtifactRecord(
            artifact_id=uuid.uuid4().hex[:16],
            filename=target.name,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            created_at=_utc_now(),
            source_name=sanitize_filename(source_name, default=""),
            fit_mode=fit_mode,
            sizes=list(sizes or []),
            upload_status="pending",
        )

        return self._register(record, target, created=created)

    @_synchronized
    def save_bundle(
        self,
        data: bytes,
        *,
        base_name: str = "icons",
    ) -> ArtifactRecord:
        """保存 ZIP 打包文件到 bundles 目录。"""
        if not data:
            raise StorageError("拒绝保存空压缩包")

        name = sanitize_filename(f"{base_name}.zip", default="icons.zip")
        target = self._bundle_target(name)

        self._check_capacity(len(data))
        try:
            _atomic_write_bytes(target, data)
        except OSError as exc:
            raise StorageError(f"写入压缩包失败：{target.name}（{exc}）") from exc

        record = ArtifactRecord(
            artifact_id=uuid.uuid4().hex[:16],
            filename=target.name,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            created_at=_utc_now(),
            source_name="",
            fit_mode="bundle",
            upload_status="pending",
        )
        return self._register(record, target, created=True)

    # ---------------- 读取 ----------------

    def list_artifacts(self, *, limit: int = 100) -> List[ArtifactRecord]:
        """列出产物，按创建时间倒序。"""
        records = self._read_index()
        records.reverse()
        return records[: max(1, limit)]

    def get_artifact(self, artifact_id: str) -> Optional[ArtifactRecord]:
        for record in self._read_index():
            if record.artifact_id == artifact_id:
                return record
        return None

    def read_artifact_bytes(self, artifact_id: str) -> bytes:
        """按 id 读取产物字节。"""
        record = self.get_artifact(artifact_id)
        if record is None:
            raise StorageError(f"产物不存在或已删除：{artifact_id}")

        base = self.bundles_dir if record.fit_mode == "bundle" else self.icons_dir
        path = self._safe_path(base, record.filename)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise StorageError(f"读取产物失败：{record.filename}（{exc}）") from exc

    def pending_artifacts(self, limit: int = 50) -> List[ArtifactRecord]:
        """取出待上传产物（供上传队列消费）。"""
        records = [r for r in self._read_index() if r.upload_status == "pending"]
        return records[: max(1, limit)]

    # ---------------- 状态更新 ----------------

    @_synchronized
    def update_status(
        self,
        artifact_id: str,
        *,
        upload_status: str,
        upload_attempts: Optional[int] = None,
        last_error: str = "",
        object_key: str = "",
    ) -> Optional[ArtifactRecord]:
        """更新上传状态。"""
        records = self._read_index()
        for record in records:
            if record.artifact_id != artifact_id:
                continue

            record.upload_status = upload_status
            if upload_attempts is not None:
                record.upload_attempts = upload_attempts
            record.last_error = last_error[:500]  # 防止超长错误信息撑爆元数据
            if upload_status == "uploaded":
                record.uploaded_at = _utc_now()
                record.object_key = object_key
                record.last_error = ""
            self._write_index(records)
            return record
        return None

    def stats(self) -> Dict[str, Any]:
        """统计信息（供管理后台展示）。"""
        records = self._read_index()
        total_bytes = sum(r.size for r in records)
        by_status: Dict[str, int] = {}
        for record in records:
            by_status[record.upload_status] = by_status.get(record.upload_status, 0) + 1
        return {
            "root": str(self.root),
            "count": len(records),
            "total_bytes": total_bytes,
            "by_status": by_status,
        }

    @_synchronized
    def prune(self, *, keep_last: int = 100, dry_run: bool = False) -> Dict[str, Any]:
        """清理历史产物：保留最近 ``keep_last`` 条，删除更旧的文件与元数据。

        解决本地 store 无界增长（借鉴 duma520 的「清除历史记录」能力）。

        安全约束：
        - 只删除 index 中登记且位于本仓库目录内的文件（路径一律经
          ``_safe_path`` 校验，越界登记直接跳过文件、仅清元数据）；
        - ``.icogen`` 元数据目录永不触碰；
        - ``dry_run=True`` 只统计不删除，但返回的 removed_files / freed_bytes /
          removed 明细与真实清理一致；不触碰任何文件，也不改写索引。

        Returns:
            含 kept / removed_files / removed_entries / freed_bytes / removed 明细。
        """
        if keep_last < 1:
            raise StorageError("保留数量必须 >= 1")

        records = self._read_index()
        total = len(records)
        if total <= keep_last:
            return {
                "kept": total, "removed_files": 0, "removed_entries": 0,
                "freed_bytes": 0, "dry_run": dry_run, "removed": [],
            }

        to_remove = records[:total - keep_last]  # 最旧的先清
        kept = records[total - keep_last:]

        removed: List[Dict[str, Any]] = []
        freed = 0
        removed_files = 0
        # 预演与真实清理走同一套统计逻辑：预演只读取大小、不删文件、不写索引，
        # 否则管理台确认框与 CLI 预演只能报「0 个文件 / 0 字节」且没有明细。
        for record in to_remove:
            base = self.bundles_dir if record.fit_mode == "bundle" else self.icons_dir
            try:
                path = self._safe_path(base, record.filename)
            except StorageError:
                # 登记异常（越界路径）：保留文件，仅清元数据
                removed.append({"filename": record.filename, "size": 0})
                continue
            try:
                size = path.stat().st_size
                if not dry_run:
                    path.unlink()
                removed_files += 1
                freed += size
                removed.append({"filename": record.filename, "size": size})
            except FileNotFoundError:
                removed.append({"filename": record.filename, "size": 0})
            except OSError as exc:
                LOGGER.warning("清理产物失败 %s：%s", record.filename, exc)

        if not dry_run:
            self._write_index(kept)

        return {
            "kept": len(kept),
            "removed_files": removed_files,
            "removed_entries": len(to_remove),
            "freed_bytes": freed,
            "dry_run": dry_run,
            "removed": removed,
        }

    @_synchronized
    def delete_artifact(self, artifact_id: str) -> ArtifactRecord:
        """删除单个产物（文件 + 元数据条目；借鉴 duma520 历史删除能力）。

        安全约束与 prune 相同：只删除仓库登记且目录内的文件
        （路径经 ``_safe_path`` 校验），文件缺失时仍会清理元数据。

        Raises:
            StorageError: 产物不存在。
        """
        records = self._read_index()
        target = next((r for r in records if r.artifact_id == artifact_id), None)
        if target is None:
            raise StorageError(f"产物不存在：{artifact_id}")

        base = self.bundles_dir if target.fit_mode == "bundle" else self.icons_dir
        try:
            path = self._safe_path(base, target.filename)
            if path.is_file():
                path.unlink()
        except (StorageError, OSError) as exc:
            # 文件删除失败不阻断元数据清理（登记已失效，保留文件无意义）
            LOGGER.warning("删除产物文件失败 %s：%s", target.filename, exc)

        kept = [r for r in records if r.artifact_id != artifact_id]
        self._write_index(kept)
        LOGGER.info("已删除产物 %s", target.filename)
        return target