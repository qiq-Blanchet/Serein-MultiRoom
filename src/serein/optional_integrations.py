"""Opt-in integrations shared by settings and runtime entry points."""
import os


def _enabled(name: str) -> bool:
    return os.getenv(name, '').strip().lower() in {'1', 'true', 'yes', 'on'}


def codex_runner_enabled() -> bool:
    return _enabled('SEREIN_ENABLE_CODEX_RUNNER')


def codex_hook_enabled() -> bool:
    return _enabled('SEREIN_ENABLE_CODEX_HOOK')
