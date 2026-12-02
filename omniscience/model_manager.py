"""Local ComfyUI model inventory and GGUF Radar integration.

The model page intentionally operates on model directories registered by
ComfyUI.  It never accepts an arbitrary filesystem path from the browser and
it never executes a model or a model-provided template.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import paths
from .util import secure_file_permissions

GGUF_RADAR_VERSION = "0.1.5"
DEFAULT_PIP_INDEX_URL = "https://pypi.tuna.tsinghua.edu.cn/simple"
MODEL_SUFFIXES = {
    ".bin",
    ".ckpt",
    ".gguf",
    ".onnx",
    ".pkl",
    ".pt",
    ".pth",
    ".safetensors",
    ".sft",
}
MODEL_CATEGORIES = (
    "checkpoints",
    "clip",
    "clip_vision",
    "controlnet",
    "diffusion_models",
    "embeddings",
    "loras",
    "style_models",
    "unet",
    "upscale_models",
    "vae",
)

_RADAR_INSTALL_LOCK = threading.Lock()
_SECURITY_CACHE_LOCK = threading.RLock()
SECURITY_CACHE_FILENAME = "model_security.json"


def _security_cache_path() -> Path:
    """Return the persistent GGUF scan cache path for the current installation."""
    return Path(paths.STATE_DIRECTORY).expanduser() / SECURITY_CACHE_FILENAME


def _load_security_cache() -> dict[str, Any]:
    """Load persisted scan results, tolerating an absent or corrupt cache."""
    cache_path = _security_cache_path()
    try:
        value = json.loads(cache_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    records = value.get("models", value)
    return records if isinstance(records, dict) else {}


def _save_security_cache(model: dict[str, Any], security: dict[str, Any]) -> None:
    """Persist one scan result atomically, keyed by the model's absolute path."""
    cache_path = _security_cache_path()
    with _SECURITY_CACHE_LOCK:
        records = _load_security_cache()
        records[str(model["path"])] = {
            "size": int(model["size"]),
            "modified_at_ns": int(model.get("modified_at_ns", 0)),
            "security": security,
        }
        payload = {"version": 1, "models": records}
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = cache_path.with_name(
            f".{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            temporary_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary_path, cache_path)
            secure_file_permissions(cache_path)
        finally:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def _restore_security(model: dict[str, Any], records: dict[str, Any]) -> None:
    """Restore a result only when the model file still has the scanned identity."""
    record = records.get(str(model["path"]))
    if not isinstance(record, dict):
        return
    try:
        same_file = (
            int(record.get("size")) == int(model["size"])
            and int(record.get("modified_at_ns")) == int(model.get("modified_at_ns", 0))
        )
    except (TypeError, ValueError):
        return
    security = record.get("security")
    if same_file and isinstance(security, dict):
        model["security"] = security


def _settings_data(settings: Any) -> dict[str, Any]:
    if hasattr(settings, "load"):
        value = settings.load()
    else:
        value = settings
    return value if isinstance(value, dict) else {}


def _configured_comfyui_root(settings: Any) -> Path | None:
    value = str(_settings_data(settings).get("comfyui_directory") or "").strip()
    if not value:
        value = str(paths.DEFAULT_COMFYUI_DIRECTORY or "").strip()
    if not value:
        return None
    root = Path(value).expanduser().resolve()
    return root if root.is_dir() else None


def _as_paths(value: Any) -> list[Path]:
    """Extract paths from ComfyUI's ``folder_names_and_paths`` values."""
    if isinstance(value, dict):
        value = value.get("paths") or value.get("folders") or []
    if isinstance(value, (tuple, list)):
        # ComfyUI stores each entry as (paths, supported_extensions).  A plain
        # list of paths is also accepted for compatibility with older forks.
        if value and isinstance(value[0], (list, tuple, set)):
            value = value[0]
        return [Path(item).expanduser() for item in value if isinstance(item, (str, os.PathLike))]
    return []


def _registered_model_directories(settings: Any) -> list[tuple[str, Path]]:
    """Return ComfyUI-registered model folders plus the standard fallback."""
    directories: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    try:
        import folder_paths  # type: ignore[import-not-found]

        registered = getattr(folder_paths, "folder_names_and_paths", {})
        if isinstance(registered, dict):
            for category, values in registered.items():
                category_name = str(category).strip() or "models"
                for value in _as_paths(values):
                    path = value.resolve()
                    if path not in seen:
                        seen.add(path)
                        directories.append((category_name, path))
        models_dir = getattr(folder_paths, "models_dir", None)
        if models_dir:
            model_root = Path(models_dir).expanduser().resolve()
        else:
            model_root = None
    except (ImportError, OSError, TypeError):
        model_root = None

    configured_root = _configured_comfyui_root(settings)
    configured_model_root = (configured_root / "models").resolve() if configured_root is not None else None
    if model_root is None:
        model_root = configured_model_root

    # Keep the default layout visible even when a custom node has registered
    # only extra model paths.  The folders are checked lazily while listing.
    if model_root is not None:
        for category in MODEL_CATEGORIES:
            path = (model_root / category).resolve()
            if path not in seen:
                seen.add(path)
                directories.append((category, path))
    if configured_model_root is not None and configured_model_root != model_root:
        for category in MODEL_CATEGORIES:
            path = (configured_model_root / category).resolve()
            if path not in seen:
                seen.add(path)
                directories.append((category, path))

    return directories


def _model_record(category: str, folder: Path, path: Path) -> dict[str, Any] | None:
    if path.suffix.casefold() not in MODEL_SUFFIXES or not path.is_file():
        return None
    try:
        stat = path.stat()
        relative = path.relative_to(folder).as_posix()
    except (OSError, ValueError):
        return None
    return {
        "id": str(path),
        "name": path.name,
        "path": str(path),
        "relative_path": relative,
        "display_path": f"{category}/{relative}",
        "category": category,
        "suffix": path.suffix.lower(),
        "size": stat.st_size,
        "modified_at": stat.st_mtime,
        "modified_at_ns": stat.st_mtime_ns,
        "security_supported": path.suffix.casefold() == ".gguf",
        "security": None,
    }


def list_models(settings: Any) -> dict[str, Any]:
    """List model files under the directories known to ComfyUI."""
    directories = _registered_model_directories(settings)
    security_cache = _load_security_cache()
    models: list[dict[str, Any]] = []
    seen_files: set[Path] = set()
    for category, folder in directories:
        if not folder.is_dir():
            continue
        try:
            candidates = sorted(folder.rglob("*"), key=lambda item: item.as_posix().casefold())
        except OSError:
            continue
        for path in candidates:
            # Keep the lexical path as the model identity.  ComfyUI commonly
            # permits symlinks into a shared model cache, so resolving the file
            # here would incorrectly reject otherwise valid model entries.
            if path in seen_files:
                continue
            record = _model_record(category, folder, path)
            if record is None:
                continue
            if record["security_supported"]:
                _restore_security(record, security_cache)
            seen_files.add(path)
            models.append(record)

    models.sort(
        key=lambda item: (
            0 if str(item.get("suffix", "")).casefold() == ".gguf" else 1,
            str(item["display_path"]).casefold(),
            str(item["path"]).casefold(),
        )
    )
    configured_root = _configured_comfyui_root(settings)
    return {
        "status": "ok",
        "message": "" if models else "ComfyUI 模型目录中暂未找到模型文件。",
        "comfyui_directory": str(configured_root) if configured_root else "",
        "directories": [str(path) for _category, path in directories],
        "count": len(models),
        "models": models,
    }


def _find_model(settings: Any, model_id: Any) -> tuple[dict[str, Any], Path]:
    value = str(model_id or "").strip()
    if not value:
        raise ValueError("模型 ID 不能为空。")
    normalized_value = ""
    try:
        candidate = Path(value).expanduser()
        if candidate.is_absolute():
            normalized_value = str(candidate.resolve())
    except (OSError, RuntimeError):
        normalized_value = ""
    inventory = list_models(settings)
    for model in inventory["models"]:
        if model["id"] == value or model["path"] == value or normalized_value in {model["id"], model["path"]}:
            return model, Path(model["path"])
    raise ValueError("模型不在 ComfyUI 当前注册的模型目录中，无法检测。请刷新模型列表后重试。")


def _json_value(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return _json_value(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_value(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "value") and not isinstance(value, (str, bytes, int, float, bool)):
        return _json_value(value.value)
    return value


def _install_radar() -> Any:
    """Import GGUF Radar, installing the pinned package from a domestic index if needed."""
    try:
        return importlib.import_module("gguf_radar")
    except (ImportError, ModuleNotFoundError):
        pass

    with _RADAR_INSTALL_LOCK:
        try:
            return importlib.import_module("gguf_radar")
        except (ImportError, ModuleNotFoundError):
            index_url = os.environ.get("OMNISCIENCE_PIP_INDEX_URL", DEFAULT_PIP_INDEX_URL).strip()
            command = [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "--index-url",
                index_url,
                f"gguf-radar=={GGUF_RADAR_VERSION}",
            ]
            try:
                completed = subprocess.run(
                    command,
                    capture_output=True,
                    check=False,
                    text=True,
                    timeout=300,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(f"自动安装 gguf-radar 失败：{exc}") from exc
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout or "未知 pip 错误").strip()
                raise RuntimeError(f"自动安装 gguf-radar 失败（国内 pip 源）：{detail[-1200:]}")
            importlib.invalidate_caches()
            try:
                return importlib.import_module("gguf_radar")
            except (ImportError, ModuleNotFoundError) as exc:
                raise RuntimeError(f"gguf-radar 已安装但无法导入：{exc}") from exc


def scan_model(settings: Any, model_id: Any) -> dict[str, Any]:
    """Scan one listed GGUF model and return a JSON-safe forensic report."""
    model, path = _find_model(settings, model_id)
    if path.suffix.casefold() != ".gguf":
        raise ValueError("安全检测暂只支持 .gguf 模型，当前文件类型不支持。")
    if not path.is_file():
        raise ValueError("模型文件不存在，请刷新模型列表后重试。")

    radar = _install_radar()
    try:
        from gguf_radar.hf_scanner import scan_local_gguf  # type: ignore[import-not-found]

        result = scan_local_gguf(str(path))
    except (ImportError, AttributeError) as exc:
        raise RuntimeError(f"gguf-radar API 不可用：{exc}") from exc
    report = _json_value(result)
    if not isinstance(report, dict):
        report = {"result": report}
    report.setdefault("target", str(path))
    report["engine"] = "gguf-radar"
    report["engine_version"] = str(getattr(radar, "__version__", GGUF_RADAR_VERSION))
    report["checked_at"] = time.time()
    report["verdict"] = str(report.get("verdict") or "ERROR").upper()
    model["security"] = report
    _save_security_cache(model, report)
    return {"model": model, "security": report}


__all__ = [
    "DEFAULT_PIP_INDEX_URL",
    "GGUF_RADAR_VERSION",
    "MODEL_SUFFIXES",
    "_install_radar",
    "_registered_model_directories",
    "list_models",
    "scan_model",
]