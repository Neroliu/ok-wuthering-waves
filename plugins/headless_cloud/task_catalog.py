"""Chinese i18n loader & dynamic task/global config schema introspection for OK-WW.

Zero-invasion: reads upstream ``i18n/zh_CN/LC_MESSAGES/ok.mo``, ``config.py``, and
``src/task/*.py`` dynamically so new upstream tasks and options automatically appear
in Chinese on both the Web Console and HTTP API without modifying any upstream file.
"""

from __future__ import annotations

import ast
import copy
import gettext
import importlib
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger("headless_cloud.task_catalog")

_FALLBACK_ZH: dict[str, str] = {
    "Exit After Task": "任务完成后退出",
    "Exit the Game and the App after Successfully Executing the Task": "成功执行任务后退出游戏和程序",
    "Basic Options": "基本设置",
    "Game Hotkey": "游戏快捷键",
    "Character Config": "角色配置",
    "Monthly Card Config": "月卡配置",
    "Daily Activities": "日常活动",
    "Echo Management": "声骸管理",
    "Multi-account": "多账号",
    "Other": "其他",
    "No": "否",
    "Yes": "是",
    "onetime": "单次任务",
    "trigger": "触发器任务",
    "Check Monthly Card": "检查月卡弹窗",
    "Monthly Card Time": "月卡弹窗时间(小时)",
    "Check for monthly card to avoid interruption of tasks": "开启以避免月卡弹窗打断任务执行",
    "Your computer's local time when the monthly card will popup, hour in (1-24)": "本地时间每天弹出月卡的小时数 (1-24)",
    "In Game Hotkey for Skills": "游戏内技能快捷键设置",
    "In-game hotkey used to open the Bag.": "游戏内打开背包的快捷键",
}

DAILY_TASK_CLASS_NAME = "DailyTask"
DAILY_TASK_ADDITIONAL_TASKS_KEY = "Additional Tasks to Run After Daily Task"
# 本地放开 Check Weekly Garden（检查每周乐园），不再强制从 DailyTask 附加任务中剥离
DISABLED_DAILY_ADDITIONAL_OPTIONS: frozenset[str] = frozenset()


def _strip_disabled_daily_options(values: Any) -> list[Any]:
    if not isinstance(values, (list, tuple)):
        return []
    return [item for item in values if str(item) not in DISABLED_DAILY_ADDITIONAL_OPTIONS]


def sanitize_task_config_data(
    class_name: str,
    config_data: dict[str, Any],
    *,
    ensure_key: bool = False,
) -> dict[str, Any]:
    """Strip any options listed in ``DISABLED_DAILY_ADDITIONAL_OPTIONS`` from ``DailyTask`` config dicts."""
    if not isinstance(config_data, dict):
        return config_data
    cleaned = dict(config_data)
    if not DISABLED_DAILY_ADDITIONAL_OPTIONS:
        return cleaned
    if str(class_name or "").strip().lower() == DAILY_TASK_CLASS_NAME.lower():
        if DAILY_TASK_ADDITIONAL_TASKS_KEY in cleaned:
            raw_val = cleaned[DAILY_TASK_ADDITIONAL_TASKS_KEY]
            if isinstance(raw_val, (list, tuple)):
                cleaned[DAILY_TASK_ADDITIONAL_TASKS_KEY] = _strip_disabled_daily_options(raw_val)
            elif str(raw_val) in DISABLED_DAILY_ADDITIONAL_OPTIONS:
                cleaned[DAILY_TASK_ADDITIONAL_TASKS_KEY] = []
        elif ensure_key:
            cleaned[DAILY_TASK_ADDITIONAL_TASKS_KEY] = []
    return cleaned


def sanitize_task_schema_meta(
    class_name: str,
    default_config: dict[str, Any],
    config_type: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Strip disabled options from ``DailyTask`` schema options & default_config."""
    if (
        not DISABLED_DAILY_ADDITIONAL_OPTIONS
        or str(class_name or "").strip().lower() != DAILY_TASK_CLASS_NAME.lower()
    ):
        return default_config, config_type
    clean_defaults = sanitize_task_config_data(class_name, default_config, ensure_key=False)
    clean_types = dict(config_type) if isinstance(config_type, dict) else {}
    add_spec = clean_types.get(DAILY_TASK_ADDITIONAL_TASKS_KEY)
    if isinstance(add_spec, dict):
        add_spec = dict(add_spec)
        if isinstance(add_spec.get("options"), (list, tuple)):
            add_spec["options"] = _strip_disabled_daily_options(add_spec["options"])
        if isinstance(add_spec.get("options_available"), (list, tuple)):
            add_spec["options_available"] = _strip_disabled_daily_options(add_spec["options_available"])
        clean_types[DAILY_TASK_ADDITIONAL_TASKS_KEY] = add_spec
    return clean_defaults, clean_types


def sanitize_daily_task_config_on_disk(
    configs_dir: str | Path,
    *,
    create_if_missing: bool = False,
) -> bool:
    """Ensure ``configs_dir/DailyTask.json`` omits any disabled options when blocklisted.

    Returns True when the file on disk was created or updated. No-op when
    ``DISABLED_DAILY_ADDITIONAL_OPTIONS`` is empty so upstream ``DailyTask``
    defaults apply cleanly without conflict.
    """
    if not DISABLED_DAILY_ADDITIONAL_OPTIONS:
        return False
    path = Path(configs_dir) / f"{DAILY_TASK_CLASS_NAME}.json"
    if not path.is_file():
        if not create_if_missing:
            return False
        data: dict[str, Any] = {DAILY_TASK_ADDITIONAL_TASKS_KEY: []}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("Failed to read %s while sanitizing DailyTask config: %s", path, e)
        return False
    if not isinstance(raw, dict):
        return False
    cleaned = sanitize_task_config_data(DAILY_TASK_CLASS_NAME, raw, ensure_key=True)
    if cleaned != raw:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    return False

# Static fallback list used only if config.py cannot be imported directly (e.g. bare python without ok-script)
_FALLBACK_CONFIG_TASKS: dict[str, list[tuple[str, str]]] = {
    "onetime": [
        ("src.task.DailyTask", "DailyTask"),
        ("src.task.GalGameTask", "GalGameTask"),
        ("src.task.RahaiBlocksTask", "RahaiBlocksTask"),
        ("src.task.FarmEchoTask", "FarmEchoTask"),
        ("src.task.NightmareNestTask", "NightmareNestTask"),
        ("src.task.TacetTask", "TacetTask"),
        ("src.task.ForgeryTask", "ForgeryTask"),
        ("src.task.SimulationTask", "SimulationTask"),
        ("src.task.CultivationTask", "CultivationTask"),
        ("src.task.MultiAccountDailyTask", "MultiAccountDailyTask"),
        ("src.task.MultiAccountConfigTask", "MultiAccountConfigTask"),
        ("src.task.MergeEchoTask", "MergeEchoTask"),
        ("src.task.EnhanceEchoTask", "EnhanceEchoTask"),
        ("src.task.ChangeEchoTask", "ChangeEchoTask"),
        ("src.task.GardenTask", "GardenTask"),
    ],
    "trigger": [
        ("src.task.AutoCombatTask", "AutoCombatTask"),
        ("src.task.AutoPickTask", "AutoPickTask"),
        ("src.task.AutoLoginTask", "AutoLoginTask"),
        ("src.task.SkipDialogTask", "AutoDialogTask"),
        ("src.task.FastTravelTask", "FastTravelTask"),
        ("src.task.MouseResetTask", "MouseResetTask"),
    ],
}

_FALLBACK_GLOBAL_CONFIGS: list[dict[str, Any]] = [
    {
        "name": "Game Hotkey",
        "description": "In Game Hotkey for Skills",
        "default_config": {
            "Echo Key": "q",
            "Liberation Key": "r",
            "Resonance Key": "e",
            "Tool Key": "t",
            "Jump Key": "space",
            "Dodge Key": "lshift",
            "Wheel Key": "tab",
            "Guidebook Key": "f2",
            "Bag Key": "b",
        },
        "config_description": {"Bag Key": "In-game hotkey used to open the Bag."},
        "config_type": {},
    },
    {
        "name": "Character Config",
        "description": "Character Config",
        "default_config": {
            "Iuno C6": False,
            "Roccia C6": False,
            "Chisa DPS": False,
            "Suoming DPS": False,
        },
        "config_description": {},
        "config_type": {},
    },
    {
        "name": "Monthly Card Config",
        "description": "Turn on to avoid interruption by monthly card when executing tasks",
        "default_config": {
            "Check Monthly Card": True,
            "Monthly Card Time": 4,
        },
        "config_description": {
            "Check Monthly Card": "Check for monthly card to avoid interruption of tasks",
            "Monthly Card Time": "Your computer's local time when the monthly card will popup, hour in (1-24)",
        },
        "config_type": {},
    },
]


class ZhTranslator:
    """Loads OK-WW's compiled Simplified Chinese gettext catalog (ok.mo) using stdlib only."""

    def __init__(self, repo_root: Path):
        self._catalogs: list[gettext.GNUTranslations] = []
        candidates = [
            repo_root / "i18n" / "zh_CN" / "LC_MESSAGES" / "ok.mo",
            Path("i18n") / "zh_CN" / "LC_MESSAGES" / "ok.mo",
        ]
        # Also load ok-script's own zh_CN catalog when installed
        try:
            import ok as _ok_mod

            ok_dir = Path(_ok_mod.__file__).resolve().parent
            candidates.append(ok_dir / "i18n" / "zh_CN" / "LC_MESSAGES" / "ok.mo")
        except Exception:
            pass

        seen: set[Path] = set()
        for path in candidates:
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved in seen or not resolved.is_file():
                continue
            seen.add(resolved)
            try:
                with resolved.open("rb") as fp:
                    self._catalogs.append(gettext.GNUTranslations(fp))
            except Exception as e:
                logger.debug("Failed to load gettext catalog %s: %s", resolved, e)

    def tr(self, text: Any) -> str:
        if text is None:
            return ""
        s = str(text)
        if not s:
            return ""
        for cat in self._catalogs:
            translated = cat.gettext(s)
            if translated != s:
                return translated
        if s in _FALLBACK_ZH:
            return _FALLBACK_ZH[s]
        return s


class _ProbeGlobalConfig:
    def get_config(self, _name: str) -> dict[str, Any]:
        return {}

    def get_config_desc(self, _name: str) -> dict[str, Any]:
        return {}


class _ProbeExecutor:
    """Minimal stub executor so upstream task classes can be instantiated for metadata introspection."""

    def __init__(self, config_folder: str = "configs"):
        self.scene = None
        self.global_config = _ProbeGlobalConfig()
        self.text_fix: dict[str, str] = {}
        self.config_folder = config_folder


def _normalize_keys(keys: Any) -> list[str]:
    if keys is None:
        return []
    return [keys] if isinstance(keys, str) else list(keys)


def _compute_visibility(config: dict[str, Any], config_types: dict[str, Any]):
    types = config_types or {}

    def active_keys(rules: dict[Any, Any], value: Any) -> set[str]:
        if isinstance(value, list):
            return {k for choice in value for k in _normalize_keys(rules.get(choice))}
        try:
            return set(_normalize_keys(rules.get(value)))
        except TypeError:
            return set()

    def visible(key: str, checking: set[str] | None = None) -> bool:
        checking = set(checking or ())
        if key in checking:
            return False
        checking.add(key)
        for parent_key, parent_type in types.items():
            rules = parent_type.get("sub_configs") if isinstance(parent_type, dict) else None
            if not isinstance(rules, dict):
                continue
            controlled = {item for keys in rules.values() for item in _normalize_keys(keys)}
            if key in controlled and (
                not visible(parent_key, checking)
                or key not in active_keys(rules, config.get(parent_key))
            ):
                return False
        return True

    return visible


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items() if not callable(v)}
    return str(value)


def _is_lock_like(value: Any) -> bool:
    return hasattr(value, "acquire") and hasattr(value, "release") and not isinstance(value, type)


def _safe_clone_meta(value: Any, _seen: set[int] | None = None) -> Any:
    """Deep-clone task/global config metadata without crashing on bound methods, locks, or ok.Config objects."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if callable(value) or _is_lock_like(value):
        return None
    if _seen is None:
        _seen = set()
    obj_id = id(value)
    if obj_id in _seen:
        return None
    if isinstance(value, Mapping):
        _seen.add(obj_id)
        try:
            return {k: _safe_clone_meta(v, _seen) for k, v in value.items()}
        finally:
            _seen.discard(obj_id)
    if isinstance(value, list):
        _seen.add(obj_id)
        try:
            return [_safe_clone_meta(v, _seen) for v in value]
        finally:
            _seen.discard(obj_id)
    if isinstance(value, tuple):
        _seen.add(obj_id)
        try:
            return tuple(_safe_clone_meta(v, _seen) for v in value)
        finally:
            _seen.discard(obj_id)
    if isinstance(value, set):
        _seen.add(obj_id)
        try:
            cloned = [_safe_clone_meta(v, _seen) for v in value]
            try:
                return set(cloned)
            except TypeError:
                return cloned
        finally:
            _seen.discard(obj_id)
    try:
        return copy.deepcopy(value)
    except Exception:
        return str(value)


def _eval_ast_node(node: ast.AST, env: dict[str, Any]) -> Any:
    """Safely evaluate simple literal / constant / list / dict AST expressions from task __init__."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return copy.deepcopy(env[node.id])
        raise KeyError(node.id)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
        key = f"self.{node.attr}"
        if key in env:
            return copy.deepcopy(env[key])
        raise KeyError(key)
    if isinstance(node, ast.List):
        return [_eval_ast_node(e, env) for e in node.elts]
    if isinstance(node, ast.Tuple):
        return [_eval_ast_node(e, env) for e in node.elts]
    if isinstance(node, ast.Dict):
        out: dict[Any, Any] = {}
        for k_node, v_node in zip(node.keys, node.values):
            if k_node is None:
                continue
            try:
                k = _eval_ast_node(k_node, env)
                v = _eval_ast_node(v_node, env)
                out[k] = v
            except Exception:
                continue
        return out
    if isinstance(node, ast.Subscript):
        container = _eval_ast_node(node.value, env)
        idx = _eval_ast_node(node.slice, env)
        return container[idx]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_eval_ast_node(node.operand, env)
    raise ValueError(f"Unsupported AST node: {type(node).__name__}")


def _extract_task_meta_from_ast(repo_root: Path, module_path: str, class_name: str) -> dict[str, Any]:
    """Pure-Python AST fallback extractor for task metadata when ok-script is not installed."""
    rel = Path(*module_path.split(".")).with_suffix(".py")
    file_path = repo_root / rel
    meta: dict[str, Any] = {
        "name": class_name,
        "description": "",
        "group_name": "",
        "default_config": {},
        "config_description": {},
        "config_type": {},
        "visible": True,
    }
    if not file_path.is_file():
        return meta
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
    except Exception:
        return meta

    env: dict[str, Any] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            try:
                env[stmt.targets[0].id] = _eval_ast_node(stmt.value, env)
            except Exception:
                pass

    target_cls = next(
        (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name),
        None,
    )
    if target_cls is None:
        return meta

    init_fn = next(
        (n for n in target_cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__"),
        None,
    )
    if init_fn is None:
        return meta

    for stmt in init_fn.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            t = stmt.targets[0]
            if isinstance(t, ast.Name):
                try:
                    env[t.id] = _eval_ast_node(stmt.value, env)
                except Exception:
                    pass
            elif isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                try:
                    val = _eval_ast_node(stmt.value, env)
                    env[f"self.{t.attr}"] = val
                    if t.attr in ("name", "description", "group_name", "visible"):
                        meta[t.attr] = val
                    elif t.attr in ("default_config", "config_description", "config_type") and isinstance(val, dict):
                        meta[t.attr] = val
                except Exception:
                    pass
            elif isinstance(t, ast.Subscript) and isinstance(t.value, ast.Attribute):
                if isinstance(t.value.value, ast.Name) and t.value.value.id == "self":
                    attr = t.value.attr
                    if attr in ("default_config", "config_description", "config_type"):
                        try:
                            k = _eval_ast_node(t.slice, env)
                            v = _eval_ast_node(stmt.value, env)
                            meta[attr][k] = v
                        except Exception:
                            pass
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) and call.func.value.id == "self":
                if call.func.attr == "add_exit_after_config":
                    meta["default_config"]["Exit After Task"] = False
                    meta["config_description"]["Exit After Task"] = (
                        "Exit the Game and the App after Successfully Executing the Task"
                    )
            elif (
                isinstance(call.func, ast.Attribute)
                and call.func.attr == "update"
                and isinstance(call.func.value, ast.Attribute)
                and isinstance(call.func.value.value, ast.Name)
                and call.func.value.value.id == "self"
                and call.args
            ):
                attr = call.func.value.attr
                if attr in ("default_config", "config_description", "config_type"):
                    try:
                        val = _eval_ast_node(call.args[0], env)
                        if isinstance(val, dict):
                            meta[attr].update(val)
                    except Exception:
                        pass
    return meta


class TaskCatalog:
    """Provides Chinese task metadata, full config schemas, and persistence synchronized with ok-script."""

    def __init__(self, repo_root: str | Path, configs_dir: str | Path = "configs"):
        self.repo_root = Path(repo_root).resolve()
        self.configs_dir = Path(configs_dir)
        self.translator = ZhTranslator(self.repo_root)
        self._meta_cache: list[dict[str, Any]] | None = None
        self._global_cache: list[dict[str, Any]] | None = None

    def tr(self, text: Any) -> str:
        return self.translator.tr(text)

    def _discover_task_specs(self) -> list[tuple[str, int, str, str]]:
        """Return list of (kind, 1-based index, module_path, class_name) from upstream config.py."""
        specs: list[tuple[str, int, str, str]] = []
        try:
            from config import config as upstream_config

            for kind, key in (("onetime", "onetime_tasks"), ("trigger", "trigger_tasks")):
                for idx, entry in enumerate(upstream_config.get(key) or [], 1):
                    specs.append((kind, idx, str(entry[0]), str(entry[1])))
            if specs:
                return specs
        except Exception:
            pass

        for kind, items in _FALLBACK_CONFIG_TASKS.items():
            for idx, (mod, cls_name) in enumerate(items, 1):
                specs.append((kind, idx, mod, cls_name))
        return specs

    def _introspect_task(self, kind: str, index: int, module_path: str, class_name: str, live_task: Any = None) -> dict[str, Any]:
        meta: dict[str, Any] | None = None

        if live_task is not None:
            meta = {
                "name": getattr(live_task, "name", class_name),
                "description": getattr(live_task, "description", "") or "",
                "group_name": getattr(live_task, "group_name", "") or "",
                "default_config": _safe_clone_meta(getattr(live_task, "default_config", None) or {}),
                "config_description": _safe_clone_meta(getattr(live_task, "config_description", None) or {}),
                "config_type": _safe_clone_meta(getattr(live_task, "config_type", None) or {}),
                "visible": bool(getattr(live_task, "visible", True)),
                "enabled": bool(getattr(live_task, "enabled", False)),
            }
        else:
            # Try live class instantiation with minimal probe executor (works whenever ok-script is installed)
            try:
                mod = importlib.import_module(module_path)
                cls = getattr(mod, class_name)
                inst = cls(executor=_ProbeExecutor(str(self.configs_dir)), app=None)
                meta = {
                    "name": getattr(inst, "name", class_name),
                    "description": getattr(inst, "description", "") or "",
                    "group_name": getattr(inst, "group_name", "") or "",
                    "default_config": _safe_clone_meta(getattr(inst, "default_config", None) or {}),
                    "config_description": _safe_clone_meta(getattr(inst, "config_description", None) or {}),
                    "config_type": _safe_clone_meta(getattr(inst, "config_type", None) or {}),
                    "visible": bool(getattr(inst, "visible", True)),
                    "enabled": False,
                }
            except Exception as e:
                logger.debug("Live probe skipped for %s.%s (%s); using AST fallback", module_path, class_name, e)
                meta = _extract_task_meta_from_ast(self.repo_root, module_path, class_name)
                meta["enabled"] = False

        raw_name = str(meta.get("name") or class_name)
        raw_desc = str(meta.get("description") or "")
        raw_group = str(meta.get("group_name") or "")
        clean_defaults, clean_config_type = sanitize_task_schema_meta(
            class_name,
            meta.get("default_config") or {},
            meta.get("config_type") or {},
        )

        return {
            "index": index,
            "kind": kind,
            "kind_label": self.tr(kind),
            "module": module_path,
            "class_name": class_name,
            "raw_name": raw_name,
            "name": self.tr(raw_name),
            "raw_description": raw_desc,
            "description": self.tr(raw_desc),
            "raw_group_name": raw_group,
            "group_name": self.tr(raw_group) if raw_group else ("单次任务" if kind == "onetime" else "触发器任务"),
            "visible": bool(meta.get("visible", True)),
            "enabled": bool(meta.get("enabled", False)),
            "default_config": clean_defaults,
            "config_description": meta.get("config_description") or {},
            "config_type": clean_config_type,
        }

    def _get_live_task_map(self, ok_inst: Any = None) -> dict[str, Any]:
        if ok_inst is None or getattr(ok_inst, "task_executor", None) is None:
            return {}
        ex = ok_inst.task_executor
        mapping: dict[str, Any] = {}
        for t in list(getattr(ex, "onetime_tasks", []) or []) + list(getattr(ex, "trigger_tasks", []) or []):
            mapping[t.__class__.__name__] = t
        return mapping

    def _all_entries(self, ok_inst: Any = None) -> list[dict[str, Any]]:
        live_map = self._get_live_task_map(ok_inst)
        if live_map:
            entries = []
            specs = self._discover_task_specs()
            for kind, idx, mod, cls_name in specs:
                entries.append(self._introspect_task(kind, idx, mod, cls_name, live_task=live_map.get(cls_name)))
            return entries

        if self._meta_cache is None:
            specs = self._discover_task_specs()
            self._meta_cache = [self._introspect_task(kind, idx, mod, cls_name) for kind, idx, mod, cls_name in specs]
        return self._meta_cache

    def list_tasks(self, ok_inst: Any = None) -> list[dict[str, Any]]:
        """List all tasks with Chinese names, descriptions, groups, and config counts."""
        out: list[dict[str, Any]] = []
        for entry in self._all_entries(ok_inst):
            fields = self._build_fields(entry, self._load_persisted_config(entry["class_name"], entry["default_config"]))
            out.append({
                "index": entry["index"],
                "kind": entry["kind"],
                "kind_label": entry["kind_label"],
                "class_name": entry["class_name"],
                "module": entry["module"],
                "name": entry["name"],
                "raw_name": entry["raw_name"],
                "description": entry["description"],
                "group_name": entry["group_name"],
                "visible": entry["visible"],
                "enabled": entry["enabled"],
                "has_config": len(fields) > 0,
                "config_count": len(fields),
            })
        return out

    def resolve_task_entry(self, selector: str | int, ok_inst: Any = None) -> dict[str, Any]:
        """Resolve a task by class_name, Chinese name, raw name, or 1-based index."""
        entries = self._all_entries(ok_inst)
        if isinstance(selector, int):
            onetime = [e for e in entries if e["kind"] == "onetime"]
            if 1 <= selector <= len(onetime):
                return onetime[selector - 1]
            raise ValueError(f"Task index out of range: {selector}")

        sel = str(selector or "").strip()
        if not sel:
            raise ValueError("Task identifier is required")
        if sel.isdigit():
            return self.resolve_task_entry(int(sel), ok_inst=ok_inst)

        low = sel.lower()
        # 1. Exact match on class_name, Chinese name, or raw_name
        for entry in entries:
            if (
                entry["class_name"].lower() == low
                or entry["name"].lower() == low
                or entry["raw_name"].lower() == low
            ):
                return entry
        # 2. Match Chinese name ignoring leading emoji/whitespace
        for entry in entries:
            stripped_zh = entry["name"].lstrip("📅🌀🌙🌊⚒️🧪👥♻️⬆️🎛️🎡⚔️🌸🔑⏭️✈️🖱️ ").lower()
            stripped_raw = entry["raw_name"].lstrip("📅🌀🌙🌊⚒️🧪👥♻️⬆️🎛️🎡⚔️🌸🔑⏭️✈️🖱️ ").lower()
            if low == stripped_zh or low == stripped_raw:
                return entry
        # 3. Unique partial match
        matches = [
            e for e in entries
            if low in e["name"].lower() or low in e["class_name"].lower() or low in e["raw_name"].lower()
        ]
        if len(matches) == 1:
            return matches[0]
        raise ValueError(f"Task not found: {selector}")

    def _config_file(self, name: str) -> Path:
        return self.configs_dir / f"{name}.json"

    def _load_persisted_config(self, config_name: str, defaults: dict[str, Any], live_obj: Any = None) -> dict[str, Any]:
        merged = _safe_clone_meta(defaults)
        if not isinstance(merged, dict):
            merged = {}
        path = self._config_file(config_name)
        if path.is_file():
            try:
                disk = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(disk, dict):
                    merged.update(disk)
            except Exception as e:
                logger.warning("Failed to read task config %s: %s", path, e)
        if live_obj is not None and getattr(live_obj, "config", None) is not None:
            try:
                for k, v in dict(live_obj.config).items():
                    merged[k] = _safe_clone_meta(v)
            except Exception:
                pass
        return sanitize_task_config_data(config_name, merged)

    def _save_persisted_config(self, config_name: str, config_data: dict[str, Any], live_obj: Any = None) -> None:
        sanitized = sanitize_task_config_data(
            config_name,
            config_data,
            ensure_key=(str(config_name).strip().lower() == DAILY_TASK_CLASS_NAME.lower()),
        )
        path = self._config_file(config_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sanitized, ensure_ascii=False, indent=2), encoding="utf-8")
        if live_obj is not None and getattr(live_obj, "config", None) is not None:
            for k, v in sanitized.items():
                try:
                    live_obj.config[k] = v
                except Exception:
                    pass

    def _build_fields(self, entry: dict[str, Any], current_config: dict[str, Any]) -> list[dict[str, Any]]:
        defaults = entry.get("default_config") or {}
        descriptions = entry.get("config_description") or {}
        config_types = entry.get("config_type") or {}
        visible_fn = _compute_visibility(current_config, config_types)

        fields: list[dict[str, Any]] = []
        # Preserve default_config order first, then any extra persisted keys
        ordered_keys = list(defaults.keys()) + [k for k in current_config.keys() if k not in defaults]
        for key in ordered_keys:
            if str(key).startswith("_"):
                continue
            type_spec = config_types.get(key)
            if isinstance(type_spec, dict) and type_spec.get("hidden"):
                continue
            resolved_type = None
            if isinstance(type_spec, dict):
                resolved_type = type_spec.get("type")
                if not resolved_type:
                    if "buttons" in type_spec or "callback" in type_spec:
                        resolved_type = "button"
                    elif "options" in type_spec:
                        resolved_type = "multi_selection" if isinstance(defaults.get(key), list) else "drop_down"
            if resolved_type in {"button", "global"}:
                continue

            value = current_config.get(key, defaults.get(key))
            default = defaults.get(key, value)
            raw_options = None
            if isinstance(type_spec, dict):
                raw_options = type_spec.get("options")
                if raw_options is None:
                    raw_options = type_spec.get("options_available")

            if resolved_type == "drop_down":
                kind = "list" if isinstance(default, list) and type_spec.get("options_available") is not None else "select"
            elif resolved_type == "multi_selection":
                kind = "multi_selection"
            elif resolved_type == "text_edit":
                kind = "multiline"
            elif resolved_type == "line_edit":
                kind = "text"
            elif isinstance(default, bool):
                kind = "boolean"
            elif isinstance(default, int):
                kind = "integer"
            elif isinstance(default, float):
                kind = "number"
            elif isinstance(default, list):
                kind = "list"
            elif isinstance(default, str) and (len(default) > 24 or "\n" in default):
                kind = "multiline"
            else:
                kind = "text"

            options_list = None
            if isinstance(raw_options, (list, tuple)):
                options_list = [{"value": _json_safe(opt), "label": self.tr(opt)} for opt in raw_options]

            sub_configs = None
            if isinstance(type_spec, dict) and isinstance(type_spec.get("sub_configs"), dict):
                sub_configs = {
                    str(k): _normalize_keys(v) for k, v in type_spec["sub_configs"].items()
                }

            fields.append({
                "key": str(key),
                "label": self.tr(key),
                "description": self.tr(descriptions.get(key, "")),
                "kind": kind,
                "value": _json_safe(value),
                "default": _json_safe(default),
                "options": options_list,
                "sub_configs": sub_configs,
                "visible": bool(visible_fn(str(key))),
                "minimum": type_spec.get("min") if isinstance(type_spec, dict) else None,
                "maximum": type_spec.get("max") if isinstance(type_spec, dict) else None,
            })
        return fields

    def _to_zh_view(self, fields: list[dict[str, Any]]) -> dict[str, Any]:
        """Build a human-readable Chinese key -> Chinese value dictionary."""
        out: dict[str, Any] = {}
        for f in fields:
            val = f["value"]
            if f["options"]:
                opt_map = {opt["value"]: opt["label"] for opt in f["options"]}
                if isinstance(val, list):
                    val = [opt_map.get(v, self.tr(v)) for v in val]
                else:
                    val = opt_map.get(val, self.tr(val) if isinstance(val, str) else val)
            out[f["label"]] = val
        return out

    def _normalize_patch_for_fields(self, fields: list[dict[str, Any]], patch: dict[str, Any]) -> dict[str, Any]:
        """Accept either canonical English keys/values OR Chinese labels/option labels and coerce types."""
        by_key = {f["key"]: f for f in fields}
        by_label = {f["label"]: f for f in fields}
        normalized: dict[str, Any] = {}

        for raw_k, raw_v in patch.items():
            field = by_key.get(raw_k) or by_label.get(raw_k)
            if field is None:
                # Keep unknown keys for forward compatibility if non-private
                if not str(raw_k).startswith("_"):
                    normalized[str(raw_k)] = raw_v
                continue
            key = field["key"]
            kind = field["kind"]
            val = raw_v

            if field["options"]:
                label_to_val = {opt["label"]: opt["value"] for opt in field["options"]}
                if kind == "multi_selection":
                    items = val if isinstance(val, list) else [val]
                    val = [label_to_val.get(str(x), x) for x in items]
                else:
                    val = label_to_val.get(str(val), val)

            if kind == "boolean":
                if isinstance(val, str):
                    val = val.strip().lower() in ("1", "true", "yes", "on", "是")
                else:
                    val = bool(val)
            elif kind == "integer":
                val = int(val)
            elif kind == "number":
                val = float(val)
            elif kind == "list" and not isinstance(val, list):
                val = [x.strip() for x in str(val).split(",") if x.strip()]

            normalized[key] = val
        return normalized

    def get_task_config_detail(self, selector: str | int, ok_inst: Any = None) -> dict[str, Any]:
        entry = self.resolve_task_entry(selector, ok_inst=ok_inst)
        live_task = self._get_live_task_map(ok_inst).get(entry["class_name"])
        current = self._load_persisted_config(entry["class_name"], entry["default_config"], live_obj=live_task)
        fields = self._build_fields(entry, current)
        return {
            "class_name": entry["class_name"],
            "name": entry["name"],
            "raw_name": entry["raw_name"],
            "description": entry["description"],
            "group_name": entry["group_name"],
            "kind": entry["kind"],
            "kind_label": entry["kind_label"],
            "config": _json_safe(current),
            "config_zh": self._to_zh_view(fields),
            "fields": fields,
        }

    def update_task_config(self, selector: str | int, patch: dict[str, Any], ok_inst: Any = None) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("Config payload must be a JSON object")
        entry = self.resolve_task_entry(selector, ok_inst=ok_inst)
        live_task = self._get_live_task_map(ok_inst).get(entry["class_name"])
        current = self._load_persisted_config(entry["class_name"], entry["default_config"], live_obj=live_task)
        fields = self._build_fields(entry, current)
        normalized = self._normalize_patch_for_fields(fields, patch)
        current.update(normalized)
        self._save_persisted_config(entry["class_name"], current, live_obj=live_task)
        return self.get_task_config_detail(entry["class_name"], ok_inst=ok_inst)

    def reset_task_config(self, selector: str | int, ok_inst: Any = None) -> dict[str, Any]:
        entry = self.resolve_task_entry(selector, ok_inst=ok_inst)
        live_task = self._get_live_task_map(ok_inst).get(entry["class_name"])
        defaults = _safe_clone_meta(entry["default_config"])
        self._save_persisted_config(entry["class_name"], defaults, live_obj=live_task)
        return self.get_task_config_detail(entry["class_name"], ok_inst=ok_inst)

    # ── Global configs (Game Hotkey / Character Config / Monthly Card Config) ──

    def _discover_global_configs(self) -> list[dict[str, Any]]:
        if self._global_cache is not None:
            return self._global_cache
        entries: list[dict[str, Any]] = []
        try:
            from config import config as upstream_config

            for opt in upstream_config.get("global_configs") or []:
                name = getattr(opt, "name", None)
                if not name:
                    continue
                entries.append({
                    "name": str(name),
                    "description": str(getattr(opt, "description", "") or ""),
                    "default_config": _safe_clone_meta(getattr(opt, "default_config", None) or {}),
                    "config_description": _safe_clone_meta(getattr(opt, "config_description", None) or {}),
                    "config_type": _safe_clone_meta(getattr(opt, "config_type", None) or {}),
                })
        except Exception:
            entries = copy.deepcopy(_FALLBACK_GLOBAL_CONFIGS)
        self._global_cache = entries
        return entries

    def list_global_configs(self, ok_inst: Any = None) -> list[dict[str, Any]]:
        out = []
        for entry in self._discover_global_configs():
            current = self._load_persisted_config(entry["name"], entry["default_config"])
            fields = self._build_fields(entry, current)
            out.append({
                "key": entry["name"],
                "name": self.tr(entry["name"]),
                "description": self.tr(entry["description"]),
                "config": _json_safe(current),
                "config_zh": self._to_zh_view(fields),
                "fields": fields,
            })
        return out

    def update_global_config(self, name: str, patch: dict[str, Any], ok_inst: Any = None) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("Global config payload must be a JSON object")
        entries = self._discover_global_configs()
        low = (name or "").strip().lower()
        target = next(
            (e for e in entries if e["name"].lower() == low or self.tr(e["name"]).lower() == low),
            None,
        )
        if target is None:
            raise ValueError(f"Global config not found: {name}")
        current = self._load_persisted_config(target["name"], target["default_config"])
        fields = self._build_fields(target, current)
        current.update(self._normalize_patch_for_fields(fields, patch))
        self._save_persisted_config(target["name"], current)
        if ok_inst is not None and getattr(ok_inst, "global_config", None) is not None:
            try:
                live_cfg = ok_inst.global_config.get_config(target["name"])
                if live_cfg is not None:
                    for k, v in current.items():
                        live_cfg[k] = v
            except Exception:
                pass
        updated_fields = self._build_fields(target, current)
        return {
            "key": target["name"],
            "name": self.tr(target["name"]),
            "description": self.tr(target["description"]),
            "config": _json_safe(current),
            "config_zh": self._to_zh_view(updated_fields),
            "fields": updated_fields,
        }
