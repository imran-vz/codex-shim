from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

from .catalog import codex_config_overrides, write_catalog, write_config
from .config import CodexConfig
from .settings import VIBEPROXY_URL, VIBEPROXY_API_URL, VibeProxySettings, default_model_slug


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = PROJECT_ROOT / ".codex-shim"
CATALOG_PATH = RUNTIME_DIR / "custom_model_catalog.json"
CONFIG_PATH = RUNTIME_DIR / "config.toml"
CODEX_CONFIG_PATH = Path.home() / ".codex" / "config.toml"
CODEX_CONFIG_BACKUP_PATH = RUNTIME_DIR / "config.toml.before-codex-shim"

DEFAULT_PROXY_PORT = 8320


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="codex-shim")
    parser.add_argument("--vibeproxy-url", default=VIBEPROXY_URL,
                        help="URL for fetching the model list (default: http://127.0.0.1:8318)")
    parser.add_argument("--vibeproxy-api-url", default=VIBEPROXY_API_URL,
                        help="URL for the Responses/Chat API (default: http://127.0.0.1:8317)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("generate")
    sub.add_parser("list")
    sub.add_parser("enable")
    sub.add_parser("disable")
    sub.add_parser("patch-app", help="Patch Codex Desktop model dropdown to allow custom catalog models.")
    sub.add_parser("restore-app", help="Restore Codex Desktop app.asar from the pre-patch backup.")

    proxy_parser = sub.add_parser("proxy", help="Run the MCP tool-flattening proxy between Codex and VibeProxy.")
    proxy_parser.add_argument("--port", type=int, default=8320, help="Proxy listen port (default: 8320)")
    proxy_parser.add_argument("--host", default="127.0.0.1", help="Proxy listen host (default: 127.0.0.1)")

    model_parser = sub.add_parser("model", help="List or set the active shim model in Codex config.")
    model_sub = model_parser.add_subparsers(dest="model_command", required=True)
    model_sub.add_parser("list")
    use_parser = model_sub.add_parser("use")
    use_parser.add_argument("model_slug")

    codex_parser = sub.add_parser("codex", help="Run Codex CLI with opt-in shim config overrides.")
    codex_parser.add_argument("args", nargs=argparse.REMAINDER)

    app_parser = sub.add_parser("app", help="Launch Codex Desktop with opt-in shim config overrides.")
    app_parser.add_argument("-m", "--model", dest="model_slug")
    app_parser.add_argument("path", nargs="?", default=".")

    args = parser.parse_args(argv)
    base_url = _effective_base_url(args.vibeproxy_api_url)

    if args.command == "generate":
        generate(args.vibeproxy_url, base_url)
        return 0
    if args.command == "list":
        return list_models(args.vibeproxy_url)
    if args.command == "enable":
        generate(args.vibeproxy_url, base_url)
        models = VibeProxySettings(args.vibeproxy_url).load()
        default_slug = _resolve_model_slug(models, None)
        config = CodexConfig(CODEX_CONFIG_PATH, CODEX_CONFIG_BACKUP_PATH)
        config.install_shim(default_slug, base_url, CATALOG_PATH, provider_name=default_slug, proxy_port=DEFAULT_PROXY_PORT)
        print(f"\nCodex will route through proxy at http://127.0.0.1:{DEFAULT_PROXY_PORT}")
        print(f"Make sure the proxy is running: codex-shim proxy")
        return 0
    if args.command == "disable":
        config = CodexConfig(CODEX_CONFIG_PATH, CODEX_CONFIG_BACKUP_PATH)
        config.remove_shim()
        return 0
    if args.command == "patch-app":
        return patch_codex_app()
    if args.command == "restore-app":
        return restore_codex_app_bundle()
    if args.command == "model":
        if args.model_command == "list":
            return list_models(args.vibeproxy_url)
        if args.model_command == "use":
            generate(args.vibeproxy_url, base_url)
            models = VibeProxySettings(args.vibeproxy_url).load()
            default_slug = _resolve_model_slug(models, args.model_slug)
            config = CodexConfig(CODEX_CONFIG_PATH, CODEX_CONFIG_BACKUP_PATH)
            config.install_shim(default_slug, base_url, CATALOG_PATH, provider_name=default_slug, proxy_port=DEFAULT_PROXY_PORT)
            print(f"Active Codex shim model: {args.model_slug}")
            return 0
    if args.command == "codex":
        generate(args.vibeproxy_url, base_url)
        exec_codex(args.vibeproxy_url, base_url, args.args)
        return 0
    if args.command == "proxy":
        return run_proxy_command(args)
    if args.command == "app":
        generate_quiet(args.vibeproxy_url, base_url)
        models = VibeProxySettings(args.vibeproxy_url).load()
        default_slug = _resolve_model_slug(models, args.model_slug)
        config = CodexConfig(CODEX_CONFIG_PATH, CODEX_CONFIG_BACKUP_PATH)
        config.install_shim(default_slug, base_url, CATALOG_PATH, provider_name=default_slug, proxy_port=DEFAULT_PROXY_PORT, quiet=True)
        return run_app_with_proxy(args.path, base_url, DEFAULT_PROXY_PORT)
    return 2


def run_proxy_command(args) -> int:
    """Run the MCP tool-flattening proxy."""
    import asyncio
    from .proxy import run_proxy
    upstream = args.vibeproxy_api_url
    if not upstream.rstrip("/").endswith("/v1"):
        upstream = upstream.rstrip("/")
    else:
        # Strip /v1 since the proxy adds paths itself
        upstream = upstream.rstrip("/").removesuffix("/v1")
    try:
        asyncio.run(run_proxy(upstream_url=upstream, port=args.port, host=args.host))
    except KeyboardInterrupt:
        print("\n[proxy] Stopped.")
    return 0


def generate(vibeproxy_url: str, base_url: str) -> None:
    models = VibeProxySettings(vibeproxy_url).load()
    write_catalog(models, CATALOG_PATH)
    default_slug = default_model_slug(models)
    write_config(models, CONFIG_PATH, CATALOG_PATH, base_url, provider_name=default_slug)
    print(f"Generated {len(models)} model entries:")
    print(f"  catalog: {CATALOG_PATH}")
    print(f"  config:  {CONFIG_PATH}")
    print("No files under ~/.codex were modified.")


def generate_quiet(vibeproxy_url: str, base_url: str) -> None:
    """Generate catalog/config without printing."""
    models = VibeProxySettings(vibeproxy_url).load()
    write_catalog(models, CATALOG_PATH)
    default_slug = default_model_slug(models)
    write_config(models, CONFIG_PATH, CATALOG_PATH, base_url, provider_name=default_slug)


def list_models(vibeproxy_url: str) -> int:
    models = VibeProxySettings(vibeproxy_url).load()
    width = max([len(m.slug) for m in models] + [4])
    for model in models:
        print(f"{model.slug:<{width}}  {model.display_name}  ->  {model.model} ({model.owned_by})")
    return 0


def exec_codex(vibeproxy_url: str, base_url: str, codex_args: list[str]) -> None:
    overrides = _override_args(vibeproxy_url, base_url)
    codex_args = list(codex_args or [])
    if codex_args[:1] == ["--"]:
        codex_args = codex_args[1:]
    args = ["codex", *overrides, *codex_args]
    os.execvp("codex", args)


def exec_codex_app(path: str) -> None:
    _quit_codex_app()
    args = ["codex", "app", path]
    subprocess.Popen(args)
    _foreground_codex_app()


def run_app_with_proxy(path: str, upstream_url: str, proxy_port: int) -> int:
    """Start proxy in background, launch Codex, keep proxy alive until Codex quits."""
    import signal
    import time
    import socket

    # Kill any existing proxy on the port
    _kill_port(proxy_port)

    # Resolve upstream (strip /v1 suffix for the proxy)
    upstream = upstream_url.rstrip("/")
    if upstream.endswith("/v1"):
        upstream = upstream.removesuffix("/v1")

    # Spawn proxy as a background subprocess
    proxy_proc = subprocess.Popen(
        [sys.executable, "-m", "codex_shim.cli",
         "--vibeproxy-api-url", upstream,
         "proxy",
         "--port", str(proxy_port),
         "--host", "127.0.0.1"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    # Wait for proxy to be ready (poll the port)
    if not _wait_for_port(proxy_port, timeout=10):
        print("Error: proxy failed to start.", file=sys.stderr)
        proxy_proc.terminate()
        return 1

    print(f"\033[32m\u2713\033[0m Proxy running on :{proxy_port} (PID {proxy_proc.pid})")

    # Launch Codex Desktop
    _quit_codex_app()
    codex_proc = subprocess.Popen(
        ["codex", "app", path],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _foreground_codex_app()

    print(f"\033[32m\u2713\033[0m Codex Desktop launched")
    print(f"  Ctrl+C to stop.")

    # Wait — keep proxy alive until user interrupts or Codex quits
    def _shutdown(signum=None, frame=None):
        print("\n\033[33mShutting down proxy...\033[0m")
        proxy_proc.terminate()
        try:
            proxy_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proxy_proc.kill()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        # Poll: exit when proxy dies or user interrupts
        while proxy_proc.poll() is None:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        _shutdown()

    return 0


def _kill_port(port: int) -> None:
    """Kill any process listening on the given port."""
    try:
        result = subprocess.run(
            ["lsof", "-ti", f":{port}"],
            capture_output=True, text=True,
        )
        for pid in result.stdout.strip().split("\n"):
            if pid.strip():
                os.kill(int(pid.strip()), 9)
        import time
        time.sleep(0.5)
    except (OSError, ValueError):
        pass


def _wait_for_port(port: int, host: str = "127.0.0.1", timeout: float = 10) -> bool:
    """Poll until a port is accepting connections."""
    import socket
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def _quit_codex_app() -> None:
    script = 'tell application "Codex" to if it is running then quit'
    try:
        subprocess.run(["osascript", "-e", script], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        import time
        time.sleep(1.0)
    except OSError:
        pass


def patch_codex_app() -> int:
    app_asar = Path("/Applications/Codex.app/Contents/Resources/app.asar")
    backup = RUNTIME_DIR / "app.asar.before-codex-shim-model-picker-patch"
    workdir = RUNTIME_DIR / "app-asar-work"
    needle = "let u=c.useHiddenModels&&o!==`amazonBedrock`,d;"
    replacement = "let u=!1,d;"

    if not app_asar.exists():
        print(f"Codex app bundle not found at {app_asar}.", file=sys.stderr)
        return 1
    if not _has_command("npx"):
        print("npx is required to patch the Electron asar bundle.", file=sys.stderr)
        return 1

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    if not backup.exists():
        backup.write_bytes(app_asar.read_bytes())
        print(f"Backed up original app.asar to {backup}.")
    versioned_backup = RUNTIME_DIR / f"app.asar.before-codex-shim-model-picker-patch.{_app_asar_hash(app_asar)[:12]}"
    if not versioned_backup.exists():
        versioned_backup.write_bytes(app_asar.read_bytes())
        print(f"Backed up current app.asar to {versioned_backup}.")

    _quit_codex_app()
    if workdir.exists():
        import shutil
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True)

    subprocess.run(["npx", "--yes", "asar", "extract", str(app_asar), str(workdir)], check=True)
    bundle_file = _find_model_queries_bundle(workdir, needle, replacement)
    if bundle_file is None:
        print("Could not find the expected model picker filter in Codex Desktop.", file=sys.stderr)
        return 1
    text = bundle_file.read_text()
    changed = False
    if replacement in text:
        print("Codex Desktop model picker patch is already applied.")
    elif needle in text:
        bundle_file.write_text(text.replace(needle, replacement))
        subprocess.run(["npx", "--yes", "asar", "pack", str(workdir), str(app_asar)], check=True)
        changed = True
        print("Patched Codex Desktop model picker allowlist filter.")
    else:
        print("Could not find the expected model picker filter in Codex Desktop.", file=sys.stderr)
        return 1
    if changed:
        _resign_codex_app()
    return 0


def restore_codex_app_bundle() -> int:
    app_asar = Path("/Applications/Codex.app/Contents/Resources/app.asar")
    backup = RUNTIME_DIR / "app.asar.before-codex-shim-model-picker-patch"
    if not backup.exists():
        print(f"No app.asar backup found at {backup}.")
        return 0
    _quit_codex_app()
    app_asar.write_bytes(backup.read_bytes())
    print(f"Restored {app_asar} from {backup}.")
    return 0


def _has_command(command: str) -> bool:
    from shutil import which
    return which(command) is not None


def _app_asar_hash(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_model_queries_bundle(workdir: Path, needle: str, replacement: str) -> Path | None:
    assets_dir = workdir / "webview" / "assets"
    if not assets_dir.exists():
        return None
    candidates = sorted(assets_dir.glob("model-queries-*.js"))
    candidates.extend(p for p in sorted(assets_dir.glob("*.js")) if p not in candidates)
    for path in candidates:
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            text = path.read_text(errors="ignore")
        if needle in text or replacement in text:
            return path
    return None


def _resign_codex_app() -> None:
    subprocess.run(
        ["codesign", "--force", "--deep", "--sign", "-", "/Applications/Codex.app"],
        check=True,
    )
    print("Re-signed Codex.app after patch.")


def _foreground_codex_app() -> None:
    import time
    script = '''
tell application "Codex" to activate
delay 0.5
tell application "System Events"
  if exists process "Codex" then
    tell process "Codex"
      set frontmost to true
      if (count of windows) is 0 then
        keystroke "n" using command down
        delay 0.3
      end if
      if (count of windows) > 0 then
        set position of window 1 to {80, 60}
        set size of window 1 to {1400, 980}
      end if
    end tell
  end if
end tell
'''
    try:
        subprocess.run(["osascript", "-e", script], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def _override_args(vibeproxy_url: str, base_url: str) -> list[str]:
    models = VibeProxySettings(vibeproxy_url).load()
    default_slug = default_model_slug(models)
    pairs = codex_config_overrides(CATALOG_PATH, default_slug, base_url, provider_name=default_slug)
    args: list[str] = []
    for pair in pairs:
        args.extend(["-c", pair])
    return args


def _resolve_model_slug(models, requested: str | None) -> str:
    if requested is None:
        current = CodexConfig(CODEX_CONFIG_PATH).read_active_model()
        return current or default_model_slug(models)
    by_slug = {model.slug: model.slug for model in models}
    by_model = {}
    for model in models:
        by_model.setdefault(model.model, []).append(model.slug)
    if requested in by_slug:
        return requested
    if requested in by_model and len(by_model[requested]) == 1:
        return by_model[requested][0]
    matches = [model.slug for model in models if requested.lower() in model.display_name.lower()]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise SystemExit(f"Ambiguous model {requested!r}. Matches: {', '.join(matches)}")
    raise SystemExit(f"Unknown shim model {requested!r}. Run: codex-shim model list")


def _effective_base_url(vibeproxy_url: str) -> str:
    base = vibeproxy_url.rstrip("/")
    if not base.endswith("/v1"):
        base = base + "/v1"
    return base


if __name__ == "__main__":
    raise SystemExit(main())
