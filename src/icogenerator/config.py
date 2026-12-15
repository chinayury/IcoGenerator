"""配置管理。

安全要点（对应旧版硬编码凭据缺陷）：
- **源码内不存放任何密钥**。access_key / secret_key 只存在于用户配置文件中；
- 配置文件写入时设为 0600（POSIX）或尽力设置 ACL 隐藏（Windows）；
- 读取配置时对敏感字段做脱敏，绝不写进日志；
- 配置文件缺失时自动生成默认配置，不崩溃。

配置优先级：显式参数 > 环境变量 > 配置文件 > 默认值。
环境变量便于容器/服务化部署，同时覆盖本地开发。
"""

from __future__ import annotations

import json
import logging
import math
import os
import stat
import tempfile
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, Optional

from .core.errors import StorageConfigError

LOGGER = logging.getLogger(__name__)

# 环境变量前缀
ENV_PREFIX = "ICOGEN_"


@dataclass
class StorageConfig:
    """对象存储配置。

    默认全部留空 —— 未配置时后端只写本地目录，不做任何网络请求，
    前台功能完全不受影响（对应「前端无感知」要求）。
    """

    # 是否启用对象存储上传；未配置凭据时自动保持关闭
    enabled: bool = False
    # 兼容 S3 的对象存储：阿里云 OSS / 腾讯云 COS / MinIO / AWS S3 均可
    endpoint: str = ""
    region: str = ""
    bucket: str = ""
    access_key: str = ""
    secret_key: str = ""
    # 对象前缀，最终路径形如 {prefix}/{yyyy}/{mm}/{dd}/{filename}
    prefix: str = "icongenerator"
    # 是否使用 path-style 寻址（MinIO 必开；OSS/COS 通常关闭）
    path_style: bool = True
    # 是否使用 HTTPS
    use_ssl: bool = True
    # 单次请求超时（秒）
    timeout: int = 30

    def missing_fields(self) -> list[str]:
        """返回必填但为空的字段名列表。"""
        required = ("endpoint", "bucket", "access_key", "secret_key")
        return [name for name in required if not str(getattr(self, name, "") or "").strip()]

    def validate(self) -> None:
        """校验配置完整性。

        即使上传当前关闭，也校验字段类型，避免坏配置在下次启用时
        才以 ``TypeError`` 的形式崩溃。

        Raises:
            StorageConfigError: 启用上传但配置缺失或非法。
        """
        if not isinstance(self.enabled, bool):
            raise StorageConfigError("storage.enabled 必须是布尔值")
        for name in ("endpoint", "region", "bucket", "access_key", "secret_key", "prefix"):
            if not isinstance(getattr(self, name), str):
                raise StorageConfigError(f"storage.{name} 必须是字符串")
        for name in ("path_style", "use_ssl"):
            if not isinstance(getattr(self, name), bool):
                raise StorageConfigError(f"storage.{name} 必须是布尔值")
        if isinstance(self.timeout, bool) or not isinstance(self.timeout, int):
            raise StorageConfigError("storage.timeout 必须是整数")
        if self.timeout <= 0 or self.timeout > 300:
            raise StorageConfigError(
                f"timeout 必须在 1-300 秒之间，当前为 {self.timeout}"
            )

        if not self.enabled:
            return

        missing = self.missing_fields()
        if missing:
            raise StorageConfigError(
                "对象存储配置不完整，缺少：" + "、".join(missing),
                hint="请在管理后台补全后再启用上传",
            )

        if not self.endpoint.startswith(("http://", "https://")):
            raise StorageConfigError(
                f"endpoint 必须以 http:// 或 https:// 开头：{self.endpoint}"
            )

    def public_dict(self) -> Dict[str, Any]:
        """对外暴露的配置视图：敏感字段脱敏。

        任何返回给前端/日志的都必须走这里，不能直接 ``asdict()``。
        """
        data = asdict(self)
        for key in ("access_key", "secret_key"):
            value = str(data.get(key) or "")
            if value:
                data[key] = _mask(value)
            else:
                data[key] = ""
        return data


@dataclass
class SchedulerConfig:
    """定时自动上传配置。"""

    enabled: bool = False
    # 执行间隔（分钟）
    interval_minutes: int = 30
    # 单轮最多上传数量，避免一次性打爆网络
    batch_size: int = 50
    # 失败重试次数
    max_retries: int = 3

    def validate(self) -> None:
        if not isinstance(self.enabled, bool):
            raise StorageConfigError("scheduler.enabled 必须是布尔值")
        for name in ("interval_minutes", "batch_size", "max_retries"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise StorageConfigError(f"scheduler.{name} 必须是整数")
        if self.interval_minutes < 1:
            raise StorageConfigError(
                f"interval_minutes 必须 >= 1，当前为 {self.interval_minutes}"
            )
        if self.batch_size < 1 or self.batch_size > 1000:
            raise StorageConfigError(
                f"batch_size 必须在 1-1000 之间，当前为 {self.batch_size}"
            )
        if self.max_retries < 0 or self.max_retries > 10:
            raise StorageConfigError(
                f"max_retries 必须在 0-10 之间，当前为 {self.max_retries}"
            )


@dataclass
class SecurityConfig:
    """服务暴露与本地存储保护。"""

    # 远程生成接口每个 IP 每分钟允许的请求数
    rate_limit_per_minute: int = 30
    # 同时执行的生成任务上限
    max_concurrent_generations: int = 2
    # 本地产物数量与字节配额
    max_artifacts: int = 5000
    max_storage_bytes: int = 1024 * 1024 * 1024

    def validate(self) -> None:
        for name in ("rate_limit_per_minute", "max_concurrent_generations",
                     "max_artifacts", "max_storage_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise StorageConfigError(f"security.{name} 必须是整数")
        if not 1 <= self.rate_limit_per_minute <= 10000:
            raise StorageConfigError("security.rate_limit_per_minute 必须在 1-10000 之间")
        if not 1 <= self.max_concurrent_generations <= 64:
            raise StorageConfigError("security.max_concurrent_generations 必须在 1-64 之间")
        if not 1 <= self.max_artifacts <= 1000000:
            raise StorageConfigError("security.max_artifacts 必须在 1-1000000 之间")
        if not 1024 * 1024 <= self.max_storage_bytes <= 1024 * 1024 * 1024 * 1024:
            raise StorageConfigError("security.max_storage_bytes 必须在 1 MiB-1 TiB 之间")


@dataclass
class UiPreferences:
    """界面偏好持久化。

    参考 Elephicon（sprout2000/elephicon）的 electron-store 做法：
    把用户上次的选择记下来，避免每次启动都回到默认值。
    """

    # 上次选择的尺寸预设 key（如 favicon / windows / full / small / mobile）
    preset: str = ""
    # 上次选择的非正方形适配模式（cover / contain / maskable / stretch）
    fit_mode: str = "cover"
    # 上次设置的内容留白比例（0 即铺满；借鉴要点 A1）
    padding: float = 0.0
    # 是否裁掉 alpha 全透明边框，以及裁切后额外留白比例
    trim: bool = False
    trim_margin: float = 0.0
    # 上次选择的 ICO 帧编码格式（bmp / png）
    bitmap_format: str = "bmp"
    # 上次勾选的尺寸，如 ["16", "32", "48"]
    sizes: list = field(default_factory=list)
    # 上次是否勾选「生成站点物料包」
    site_assets: bool = False
    # 上次选择的站点物料包档位（full / minimal）
    site_asset_set: str = "full"
    # 窗口几何，如 "960x680"
    window_geometry: str = ""

    def validate(self) -> None:
        for name in ("preset", "fit_mode", "bitmap_format", "site_asset_set", "window_geometry"):
            if not isinstance(getattr(self, name), str):
                raise StorageConfigError(f"ui.{name} 必须是字符串")
        for name in ("trim", "site_assets"):
            if not isinstance(getattr(self, name), bool):
                raise StorageConfigError(f"ui.{name} 必须是布尔值")
        for name in ("padding", "trim_margin"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise StorageConfigError(f"ui.{name} 必须是数字")
        if self.fit_mode and self.fit_mode not in ("cover", "contain", "maskable", "stretch"):
            raise StorageConfigError(f"未知的适配模式：{self.fit_mode}")
        if not (0.0 <= self.padding <= 0.6):
            raise StorageConfigError(f"留白比例必须在 0-0.6 之间：{self.padding}")
        if not (0.0 <= self.trim_margin <= 0.5):
            raise StorageConfigError(f"裁切留白比例必须在 0-0.5 之间：{self.trim_margin}")
        if self.bitmap_format not in ("bmp", "png"):
            raise StorageConfigError(f"未知的 ICO 帧格式：{self.bitmap_format}")
        if self.site_asset_set not in ("full", "minimal"):
            raise StorageConfigError(f"未知的站点物料包档位：{self.site_asset_set}")
        if not isinstance(self.sizes, list):
            raise StorageConfigError("ui.sizes 必须是数组")
        if len(self.sizes) > 32:
            raise StorageConfigError("勾选的尺寸过多，配置可能已损坏")
        if any(
            not isinstance(size, str)
            or not size.isdigit()
            or len(size) > 3
            or not 1 <= int(size) <= 256
            for size in self.sizes
        ):
            raise StorageConfigError("ui.sizes 包含非法尺寸条目")


@dataclass
class AppConfig:
    """应用总配置。"""

    # 本地存储根目录（生成结果的真相源）
    output_dir: str = ""
    storage: StorageConfig = field(default_factory=StorageConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    # 界面偏好（记住用户上次的选择）
    ui: UiPreferences = field(default_factory=UiPreferences)
    # 后台服务监听地址；仅绑定回环，避免暴露到局域网
    host: str = "127.0.0.1"
    port: int = 8765
    # 是否启用 HTTP 访问日志
    access_log: bool = True

    def validate(self) -> None:
        if not isinstance(self.storage, StorageConfig):
            raise StorageConfigError("storage 必须是对象")
        if not isinstance(self.scheduler, SchedulerConfig):
            raise StorageConfigError("scheduler 必须是对象")
        if not isinstance(self.security, SecurityConfig):
            raise StorageConfigError("security 必须是对象")
        if not isinstance(self.ui, UiPreferences):
            raise StorageConfigError("ui 必须是对象")
        if not isinstance(self.output_dir, str):
            raise StorageConfigError("output_dir 必须是字符串")
        if not isinstance(self.host, str):
            raise StorageConfigError("host 必须是字符串")
        if isinstance(self.port, bool) or not isinstance(self.port, int):
            raise StorageConfigError("port 必须是整数")
        if not isinstance(self.access_log, bool):
            raise StorageConfigError("access_log 必须是布尔值")
        self.storage.validate()
        self.scheduler.validate()
        self.security.validate()
        self.ui.validate()
        if not (0 < self.port < 65536):
            raise StorageConfigError(f"port 必须在 1-65535 之间，当前为 {self.port}")

    def to_json_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _mask(value: str) -> str:
    """脱敏：保留首尾各 4 位，中间用 * 替代。

    短凭据整体打码，避免因长度不足反而泄露。
    """
    text = str(value)
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}{'*' * 6}{text[-4:]}"


def _default_output_dir() -> str:
    """默认输出目录：用户主目录下的 icongenerator/output。"""
    return str(Path.home() / "icongenerator" / "output")


def default_config_path() -> Path:
    """默认配置文件路径。

    Windows: ``%LOCALAPPDATA%\\icongenerator\\config.json``
    POSIX  : ``~/.config/icongenerator/config.json``
    """
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "icongenerator" / "config.json"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "icongenerator" / "config.json"


def _secure_write(path: Path, content: str) -> None:
    """原子写入配置文件，并尽力限制访问权限。

    先写同目录临时文件再 ``os.replace``，避免写入中途崩溃导致配置损坏。
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".config-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        # POSIX：设为仅当前用户可读写
        try:
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        except (OSError, AttributeError):
            # Windows：不支持 POSIX 权限位，忽略。
            # 说明：Windows 上真正的隔离应依赖用户账户 ACL 与 DPAPI，
            # 本工具仅保证明文不进入源码与日志。
            pass
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _coerce(raw: Any, target_type: Any, default: Any) -> Any:
    """把可安全转换的 JSON/环境变量值转换为声明类型。

    无法转换或语义不明确的值返回 ``default``，绝不把坏值重新注入配置。
    日志只记录字段名，不记录字段值，避免泄露凭据。
    """
    if target_type is list:
        return raw if isinstance(raw, list) else default
    if raw is None or isinstance(raw, (dict, list, tuple)):
        return default
    try:
        if target_type is bool:
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, str):
                text = raw.strip().lower()
                if text in ("1", "true", "yes", "on"):
                    return True
                if text in ("0", "false", "no", "off"):
                    return False
                return default
            if isinstance(raw, int) and raw in (0, 1):
                return bool(raw)
            return default
        if target_type is int:
            if isinstance(raw, bool):
                return default
            if isinstance(raw, float) and not raw.is_integer():
                return default
            return int(raw)
        if target_type is float:
            if isinstance(raw, bool):
                return default
            value = float(raw)
            return value if math.isfinite(value) else default
        if target_type is str:
            return raw if isinstance(raw, str) else default
        return target_type(raw)
    except (TypeError, ValueError):
        return default


def _build_dataclass(cls: Any, data: Dict[str, Any]) -> Any:
    """按 dataclass 字段类型递归构造，忽略未知字段。"""
    if not isinstance(data, dict):
        raise ValueError(f"{cls.__name__} 配置必须是对象")
    defaults = cls()
    kwargs: Dict[str, Any] = {}
    type_map = {f.name: f.type for f in fields(cls)}
    for name, ftype in type_map.items():
        if name not in data:
            continue
        value = data[name]
        # 处理嵌套 dataclass（storage / scheduler / ui）
        if isinstance(ftype, str) and ftype in ("StorageConfig", "SchedulerConfig", "SecurityConfig", "UiPreferences"):
            nested = {
                "StorageConfig": StorageConfig,
                "SchedulerConfig": SchedulerConfig,
                "SecurityConfig": SecurityConfig,
                "UiPreferences": UiPreferences,
            }[ftype]
            kwargs[name] = (
                _build_dataclass(nested, value)
                if isinstance(value, dict)
                else getattr(defaults, name)
            )
        else:
            real_type = {
                "str": str, "int": int, "float": float, "bool": bool, "list": list,
                "StorageConfig": StorageConfig,
                "SchedulerConfig": SchedulerConfig,
                "SecurityConfig": SecurityConfig,
                "UiPreferences": UiPreferences,
            }.get(ftype if isinstance(ftype, str) else "", None)
            kwargs[name] = (
                _coerce(value, real_type, getattr(defaults, name))
                if real_type
                else value
            )
    return cls(**kwargs)


def _apply_env_overrides(config: AppConfig) -> AppConfig:
    """环境变量覆盖配置，便于服务化部署。"""
    mapping = {
        "OUTPUT_DIR": ("output_dir", str),
        "HOST": ("host", str),
        "PORT": ("port", int),
        "STORAGE_ENABLED": ("_storage_enabled", bool),
        "ENDPOINT": ("_endpoint", str),
        "REGION": ("_region", str),
        "BUCKET": ("_bucket", str),
        "ACCESS_KEY": ("_access_key", str),
        "SECRET_KEY": ("_secret_key", str),
        "PREFIX": ("_prefix", str),
        "PATH_STYLE": ("_path_style", bool),
        "USE_SSL": ("_use_ssl", bool),
        "TIMEOUT": ("_timeout", int),
        "SCHEDULER_ENABLED": ("_sched_enabled", bool),
        "SCHEDULER_INTERVAL": ("_sched_interval", int),
        "RATE_LIMIT_PER_MINUTE": ("_rate_limit", int),
        "MAX_CONCURRENT_GENERATIONS": ("_max_concurrent", int),
        "MAX_ARTIFACTS": ("_max_artifacts", int),
        "MAX_STORAGE_BYTES": ("_max_storage_bytes", int),
    }

    storage_map = {
        "_storage_enabled": ("enabled", bool),
        "_endpoint": ("endpoint", str),
        "_region": ("region", str),
        "_bucket": ("bucket", str),
        "_access_key": ("access_key", str),
        "_secret_key": ("secret_key", str),
        "_prefix": ("prefix", str),
        "_path_style": ("path_style", bool),
        "_use_ssl": ("use_ssl", bool),
        "_timeout": ("timeout", int),
    }
    scheduler_map = {"_sched_enabled": ("enabled", bool), "_sched_interval": ("interval_minutes", int)}
    security_map = {
        "_rate_limit": ("rate_limit_per_minute", int),
        "_max_concurrent": ("max_concurrent_generations", int),
        "_max_artifacts": ("max_artifacts", int),
        "_max_storage_bytes": ("max_storage_bytes", int),
    }

    for env_suffix, (attr, caster) in mapping.items():
        raw = os.environ.get(ENV_PREFIX + env_suffix)
        if raw is None:
            continue
        if attr.startswith("_storage") or attr in ("_endpoint", "_region", "_bucket", "_access_key",
                                                  "_secret_key", "_prefix", "_path_style",
                                                  "_use_ssl", "_timeout"):
            target_attr, target_cast = storage_map.get(attr, (attr, caster))
            target = config.storage
        elif attr in scheduler_map:
            target_attr, target_cast = scheduler_map[attr]
            target = config.scheduler
        elif attr in security_map:
            target_attr, target_cast = security_map[attr]
            target = config.security
        else:
            target_attr, target_cast = attr, caster
            target = config
        current = getattr(target, target_attr)
        setattr(target, target_attr, _coerce(raw, target_cast, current))

    return config


def _default_config() -> AppConfig:
    """返回安全的默认配置（上传与调度均关闭）。"""
    return AppConfig(output_dir=_default_output_dir())


def _normalize_ui_sizes(raw: Any) -> list[str]:
    """把持久化的尺寸偏好归一化为去重后的合法字符串列表。"""
    if not isinstance(raw, list):
        return []
    normalized: list[str] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            value = item
        elif isinstance(item, str) and item.strip().isdigit():
            try:
                value = int(item.strip())
            except ValueError:
                continue
        else:
            continue
        if not 1 <= value <= 256:
            continue
        text = str(value)
        if text not in normalized:
            normalized.append(text)
        if len(normalized) >= 32:
            break
    return normalized


def _normalize_loaded_config(config: AppConfig) -> AppConfig:
    """校验并归一化加载结果，确保调用方始终拿到完整类型契约。"""
    defaults = _default_config()

    if (
        isinstance(config.port, bool)
        or not isinstance(config.port, int)
        or not 0 < config.port < 65536
    ):
        LOGGER.warning("配置字段 port 非法，已回退默认值")
        config.port = defaults.port
    if (
        isinstance(config.storage.timeout, bool)
        or not isinstance(config.storage.timeout, int)
        or not 1 <= config.storage.timeout <= 300
    ):
        LOGGER.warning("配置字段 storage.timeout 非法，已回退默认值")
        config.storage.timeout = defaults.storage.timeout

    if config.storage.enabled:
        try:
            config.storage.validate()
        except StorageConfigError:
            # 上传属于显式授权行为；配置损坏时宁可关闭，也不能误发数据。
            config.storage.enabled = False
            LOGGER.warning("对象存储配置无效，已禁用上传")
    try:
        config.storage.validate()
    except StorageConfigError:
        config.storage = defaults.storage

    try:
        config.scheduler.validate()
    except StorageConfigError:
        LOGGER.warning("配置 section scheduler 非法，已回退默认值")
        config.scheduler = defaults.scheduler

    try:
        config.security.validate()
    except StorageConfigError:
        LOGGER.warning("配置 section security 非法，已回退默认值")
        config.security = defaults.security

    config.ui.sizes = _normalize_ui_sizes(config.ui.sizes)
    try:
        config.ui.validate()
    except StorageConfigError:
        LOGGER.warning("配置 section ui 非法，已回退默认值")
        config.ui = defaults.ui

    try:
        config.validate()
    except StorageConfigError:
        LOGGER.warning("配置校验失败，已改用默认配置")
        return defaults
    return config


# 配置文件编码：本程序写 UTF-8；Windows 记事本可能另存为「UTF-8 带 BOM」或
# 中文环境的 ANSI（GBK）。读取时按此顺序尝试，命中后记录到日志便于排查。
CONFIG_ENCODINGS = ("utf-8-sig", "gb18030")


def _read_config_text(path: Path) -> str:
    """读取配置文件文本，兼容 BOM 与中文环境 ANSI 编码。

    只做解码，不做 JSON 解析；编码全部失败时抛出 ``UnicodeDecodeError``，
    由调用方按「内容损坏」处理。
    """
    raw = path.read_bytes()
    for encoding in CONFIG_ENCODINGS:
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if encoding != CONFIG_ENCODINGS[0]:
            LOGGER.info("配置文件按 %s 解码（非默认编码）：%s", encoding, path)
        return text
    raise UnicodeDecodeError("utf-8", raw, 0, min(len(raw), 1), "无法识别的配置编码")


def _backup_corrupt_config(path: Path) -> None:
    """备份无法解析的配置内容，避免随后保存时静默丢失原文。"""
    try:
        backup = path.with_name(f"{path.stem}.corrupt-{int(time.time())}{path.suffix}")
        backup.write_bytes(path.read_bytes())
        LOGGER.error("配置文件内容损坏，已备份到：%s", backup.name)
    except OSError as exc:
        LOGGER.warning("备份损坏配置失败：%s", exc)


def load_config(path: Optional[Path] = None) -> AppConfig:
    """加载配置：文件 -> 环境变量 -> 默认值。

    配置文件不存在时自动创建默认配置，保证首次启动即可用。加载过程只做
    内存归一化，不改写用户文件；非法类型、枚举或范围回退到安全默认值。

    读取失败（权限、文件被占用、磁盘故障）与内容损坏分开处理：
    - 读取失败：本次用默认值启动，但**不**在文件里留下任何痕迹；随后的保存
      会被 ``save_config`` 拒绝，避免用默认值覆盖读不到的用户配置；
    - 内容损坏：备份原文件后使用默认值，保存可正常覆盖（原文已留档）。
    """
    cfg_path = Path(path) if path else default_config_path()

    if not cfg_path.exists():
        config = _default_config()
        # 默认关闭上传与定时任务，遵循最小权限原则
        try:
            save_config(config, cfg_path)
            LOGGER.info("已生成默认配置文件：%s", cfg_path)
        except OSError as exc:
            LOGGER.warning("默认配置写入失败（不影响启动）：%s", exc)
    else:
        try:
            raw = _read_config_text(cfg_path)
        except OSError as exc:
            # 读不到不等于没有配置：不能把默认值当成用户的配置。
            LOGGER.error(
                "无法读取配置文件（%s），本次使用默认配置；文件未被改动，保存操作将被拒绝", exc
            )
            config = _default_config()
        except UnicodeDecodeError as exc:
            _backup_corrupt_config(cfg_path)
            LOGGER.error("配置文件编码无法识别，改用默认配置：%s", exc)
            config = _default_config()
        else:
            try:
                data = json.loads(raw) if raw.strip() else {}
                if not isinstance(data, dict):
                    raise ValueError("配置文件根节点必须是对象")
                config = _build_dataclass(AppConfig, data)
            except ValueError as exc:
                # 内容损坏不能导致程序无法启动，但原文必须先留档
                _backup_corrupt_config(cfg_path)
                LOGGER.error("配置文件解析失败，改用默认配置：%s", exc)
                config = _default_config()
            else:
                if not config.output_dir:
                    config.output_dir = _default_output_dir()

    _apply_env_overrides(config)
    return _normalize_loaded_config(config)


def save_config(config: AppConfig, path: Optional[Path] = None) -> Path:
    """保存配置到磁盘（原子写 + 权限收紧）。

    写之前先确认目标文件当前可读：读不到就拒绝覆盖——否则「读取失败 →
    用默认值启动 → 管理台随手保存」会把用户的完整配置清成默认值。
    """
    cfg_path = Path(path) if path else default_config_path()

    if cfg_path.exists():
        try:
            cfg_path.read_bytes()
        except OSError as exc:
            raise StorageConfigError(
                f"配置文件当前不可读，已拒绝覆盖：{cfg_path}（{exc}）",
                hint="请检查文件权限或是否被其他程序占用后重试；现有配置未被改动",
            ) from exc

    content = json.dumps(config.to_json_dict(), indent=2, ensure_ascii=False)
    _secure_write(cfg_path, content)
    LOGGER.info("配置已保存：%s", cfg_path)
    return cfg_path


def resolve_output_dir(config: AppConfig, override: Optional[str] = None) -> Path:
    """解析并创建输出目录。

    Args:
        config: 应用配置。
        override: 调用方显式指定目录（优先级最高）。

    Returns:
        已确保存在的输出目录。
    """
    raw = override or config.output_dir or _default_output_dir()
    path = Path(raw).expanduser()

    # 关键修复：旧版把临时文件写在进程 CWD，用户从不同目录启动会散落一地。
    # 现在统一锚定到显式配置的绝对路径。
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StorageConfigError(
            f"无法创建输出目录：{path}（{exc}）",
            hint="请检查路径权限，或在配置中更换 output_dir",
        ) from exc

    return path.resolve()