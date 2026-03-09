from __future__ import annotations

import functools
import importlib
import sys
from pathlib import Path

import yaml
from loguru import logger

from .registry import star_handlers_registry, star_map, star_registry
from ..api.context import Context
from ...api.star.star import StarMetadata


class StarManager:
    def __init__(self, context: Context) -> None:
        self.context = context

    def discover_star(self, root_dir: Path | None = None) -> list[StarMetadata]:
        plugin_root = Path.cwd() if root_dir is None else Path(root_dir).resolve()
        metadata, _ = self.discover_stars([plugin_root])
        return metadata

    def discover_stars(
        self,
        plugin_roots: list[Path],
    ) -> tuple[list[StarMetadata], dict[str, str]]:
        self._clear_registries()

        loaded_metadata: list[StarMetadata] = []
        skipped_plugins: dict[str, str] = {}
        for plugin_root in plugin_roots:
            metadata, error = self._load_single_plugin(Path(plugin_root).resolve())
            if metadata is not None:
                loaded_metadata.append(metadata)
            elif error is not None:
                skipped_plugins[plugin_root.name] = error

        logger.info(f"Discovered {len(star_handlers_registry)} star handlers:")
        for handler in star_handlers_registry:
            logger.info(
                f" - {handler.handler_full_name} with {len(handler.event_filters)} filters"
            )

        return loaded_metadata, skipped_plugins

    def _load_single_plugin(
        self,
        root_dir: Path,
    ) -> tuple[StarMetadata | None, str | None]:
        manifest_path = root_dir / "plugin.yaml"
        logger.info(f"Loading plugin from: {manifest_path}")
        if not manifest_path.exists():
            message = f"No plugin.yaml found at {manifest_path}"
            logger.warning(message)
            return None, "missing plugin.yaml"

        try:
            manifest_data = (
                yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
            )
        except Exception as exc:
            logger.error(f"Failed to read plugin manifest {manifest_path}: {exc}")
            return None, f"failed to read plugin manifest: {exc}"

        plugin_name = manifest_data.get("name")
        if not plugin_name:
            logger.error("Plugin name is required in plugin.yaml.")
            return None, "plugin name is required in plugin.yaml"

        previous_handlers = list(star_handlers_registry._handlers)
        previous_handler_map = dict(star_handlers_registry.star_handlers_map)
        previous_star_map = dict(star_map)
        previous_star_registry = list(star_registry)

        try:
            metadata = self._import_plugin_components(root_dir, manifest_data)
        except Exception as exc:
            self._restore_registries(
                previous_handlers,
                previous_handler_map,
                previous_star_map,
                previous_star_registry,
            )
            self._purge_plugin_modules(root_dir)
            logger.error(f"Failed to load plugin {plugin_name}: {exc}")
            return None, str(exc)

        self._purge_plugin_modules(root_dir)
        return metadata, None

    def _import_plugin_components(
        self,
        root_dir: Path,
        manifest_data: dict,
    ) -> StarMetadata:
        components = manifest_data.get("components", [])
        if not isinstance(components, list) or not components:
            raise RuntimeError("components must be a non-empty list")

        existing_handler_names = {
            handler.handler_full_name for handler in star_handlers_registry
        }
        plugin_dir_str = str(root_dir.resolve())
        if plugin_dir_str not in sys.path:
            sys.path.insert(0, plugin_dir_str)
            logger.debug(f"Added {plugin_dir_str} to sys.path")

        full_name_list: list[str] = []
        for component in components:
            component_class = component.get("class", "")
            logger.debug(f"Loading component: {component_class}")
            if not component_class:
                raise RuntimeError("component class is required")

            try:
                module_path, class_name = component_class.rsplit(":", 1)
            except ValueError as exc:
                raise RuntimeError(
                    f"invalid component class {component_class!r}"
                ) from exc
            if not module_path:
                raise RuntimeError(
                    f"invalid component without module: {component_class!r}"
                )

            logger.info(f"Importing module: {module_path}")
            parent_module = module_path.split(".", 1)[0]
            sys.modules.pop(module_path, None)
            sys.modules.pop(parent_module, None)

            module = importlib.import_module(module_path)
            logger.info(f"Successfully loaded component module: {module_path}")
            component_cls = getattr(module, class_name)
            component_instance = component_cls(self.context)

            new_handlers = [
                handler
                for handler in star_handlers_registry
                if handler.handler_full_name.startswith(f"{component_class}.")
                and handler.handler_full_name not in existing_handler_names
            ]

            if not new_handlers:
                raise RuntimeError(
                    f"component {component_class} did not register any handlers"
                )

            duplicate_handlers = [
                handler.handler_full_name
                for handler in star_handlers_registry
                if handler.handler_full_name.startswith(f"{component_class}.")
                and handler.handler_full_name in existing_handler_names
            ]
            if duplicate_handlers:
                raise RuntimeError(
                    "duplicate handlers detected: "
                    + ", ".join(sorted(duplicate_handlers))
                )

            for handler in new_handlers:
                handler.handler = functools.partial(handler.handler, component_instance)
                full_name_list.append(handler.handler_full_name)
                existing_handler_names.add(handler.handler_full_name)

        logo_path = None
        plugin_logo = root_dir / "logo.png"
        if plugin_logo.exists():
            logo_path = str(plugin_logo)

        star_module_path = f"{manifest_data['name']}.main"
        metadata = StarMetadata(
            name=manifest_data.get("name"),
            author=manifest_data.get("author"),
            desc=manifest_data.get("desc"),
            version=manifest_data.get("version"),
            repo=manifest_data.get("repo"),
            module_path=star_module_path,
            root_dir_name=root_dir.name,
            reserved=False,
            star_handler_full_names=full_name_list,
            display_name=manifest_data.get("display_name"),
            logo_path=logo_path,
        )
        star_map[star_module_path] = metadata
        star_registry.append(metadata)
        return metadata

    def _clear_registries(self) -> None:
        star_handlers_registry.clear()
        star_map.clear()
        star_registry.clear()

    def _restore_registries(
        self,
        handlers,
        handler_map,
        metadata_map,
        metadata_registry,
    ) -> None:
        star_handlers_registry._handlers = handlers
        star_handlers_registry.star_handlers_map = handler_map
        star_map.clear()
        star_map.update(metadata_map)
        star_registry.clear()
        star_registry.extend(metadata_registry)

    def _purge_plugin_modules(self, root_dir: Path) -> None:
        root_dir = root_dir.resolve()
        modules_to_remove: list[str] = []
        for module_name, module in list(sys.modules.items()):
            module_file = getattr(module, "__file__", None)
            if not module_file:
                continue
            try:
                module_path = Path(module_file).resolve()
            except OSError:
                continue
            if module_path.is_relative_to(root_dir):
                modules_to_remove.append(module_name)

        for module_name in modules_to_remove:
            sys.modules.pop(module_name, None)
