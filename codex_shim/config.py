from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from typing import Any

try:
    import tomli_w
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "codex-shim requires 'tomli_w' for TOML config management. "
        "Install it: pip install tomli_w"
    ) from exc


_SHIM_TOP_LEVEL_KEYS = {"model", "model_provider", "model_catalog_json"}
_SHIM_PROVIDER_TABLE = "vibeproxy_shim"

# Feature flags that must be enabled for plugin tools to be injected into
# non-native model conversations. Without these, Computer Use / Browser Use
# tools are gated off even though the MCP servers are running.
_SHIM_FEATURE_FLAGS = [
    "computer_use",
    "browser_use",
    "browser_use_external",
    "enable_mcp_apps",
    "apps",
    "plugins",
    "tool_call_mcp_elicitation",
    "tool_search",
]


class CodexConfig:
    """Structured manipulation of the user's ~/.codex/config.toml."""

    def __init__(self, path: Path, backup_path: Path | None = None) -> None:
        self.path = path
        self.backup_path = backup_path

    # --------------------------------------------------------------------- #
    # Public API
    # --------------------------------------------------------------------- #

    def read_active_model(self) -> str | None:
        """Return the current top-level *model* value, or None."""
        data = self._load()
        if data is None:
            return None
        value = data.get("model")
        return str(value).strip('"') if value is not None else None

    def install_shim(
        self,
        default_slug: str,
        base_url: str,
        catalog_path: Path,
        provider_name: str | None = None,
        proxy_port: int | None = None,
        quiet: bool = False,
    ) -> None:
        """Write shim-managed keys into the config, backing up first.
        
        If proxy_port is set, base_url is rewritten to the local proxy address.
        """
        self._maybe_backup()
        data = self._load()
        if data is None:
            print(
                f"Warning: skipping shim install because {self.path} is not valid TOML.",
                file=sys.stderr,
            )
            return
        data = self._remove_shim_data(data)
        data["model"] = default_slug
        data["model_provider"] = "vibeproxy_shim"
        data["model_catalog_json"] = str(catalog_path)

        effective_url = base_url
        if proxy_port is not None:
            effective_url = f"http://127.0.0.1:{proxy_port}/v1"

        providers = data.setdefault("model_providers", {})
        providers[_SHIM_PROVIDER_TABLE] = {
            "name": provider_name or default_slug,
            "base_url": effective_url,
            "wire_api": "responses",
            "experimental_bearer_token": "dummy",
            "request_max_retries": 3,
            "stream_max_retries": 3,
            "stream_idle_timeout_ms": 600_000,
        }

        # Enable feature flags required for plugin tools (Computer Use, Browser, etc.)
        # These are model-gated by Codex and won't activate without explicit enablement
        # when using a custom model provider.
        features = data.setdefault("features", {})
        for flag in _SHIM_FEATURE_FLAGS:
            if flag not in features:
                features[flag] = True

        self._save(data)
        if not quiet:
            print(f"Installed shim config into {self.path}.")
            if self.backup_path is not None and self.backup_path.exists():
                print(f"Original backup: {self.backup_path}")

    def remove_shim(self) -> None:
        """Restore backup if present, otherwise strip shim keys from config."""
        if self.backup_path is not None and self.backup_path.exists():
            self.path.write_text(self.backup_path.read_text())
            self.backup_path.unlink()
            print(f"Restored original {self.path}.")
            return

        data = self._load()
        if data is None:
            print(
                f"Warning: skipping shim removal because {self.path} is not valid TOML.",
                file=sys.stderr,
            )
            return

        data = self._remove_shim_data(data)
        self._save(data)
        print(f"Removed shim config from {self.path}.")

    # --------------------------------------------------------------------- #
    # Helpers
    # --------------------------------------------------------------------- #

    def _maybe_backup(self) -> None:
        if self.backup_path is None or self.backup_path.exists():
            return
        if self.path.exists():
            self.backup_path.write_text(self.path.read_text())

    def _load(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return {}
        try:
            with self.path.open("rb") as f:
                return tomllib.load(f)
        except tomllib.TOMLDecodeError as exc:
            print(f"Warning: failed to parse {self.path}: {exc}", file=sys.stderr)
            return None

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("wb") as f:
            tomli_w.dump(data, f)

    def _remove_shim_data(self, data: dict[str, Any]) -> dict[str, Any]:
        for key in _SHIM_TOP_LEVEL_KEYS:
            data.pop(key, None)
        providers = data.get("model_providers")
        if isinstance(providers, dict):
            providers.pop(_SHIM_PROVIDER_TABLE, None)
            if not providers:
                data.pop("model_providers")
        # Remove feature flags we injected (only if they're True, meaning
        # we likely set them; don't remove if user explicitly set to False).
        features = data.get("features")
        if isinstance(features, dict):
            for flag in _SHIM_FEATURE_FLAGS:
                if features.get(flag) is True:
                    del features[flag]
            if not features:
                data.pop("features", None)
        return data
