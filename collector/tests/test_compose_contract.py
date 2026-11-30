from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

COMPOSE_PATH = Path(__file__).resolve().parents[1] / "docker-compose.yml"


def _scalar(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        return raw[1:-1]
    return raw


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse mappings and lists of scalars; skip comments/blanks. Compose-file subset."""
    entries: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        entries.append((indent, stripped))

    def parse(index: int, min_indent: int) -> tuple[Any, int]:
        if index >= len(entries) or entries[index][0] < min_indent:
            return None, index
        indent, token = entries[index]
        if token.startswith("- "):
            items: list[Any] = []
            while index < len(entries):
                item_indent, item_token = entries[index]
                if item_indent != indent or not item_token.startswith("- "):
                    break
                items.append(_scalar(item_token[2:].strip()))
                index += 1
            return items, index

        mapping: dict[str, Any] = {}
        while index < len(entries):
            key_indent, key_token = entries[index]
            if key_indent != indent or key_token.startswith("- "):
                break
            key, sep, rest = key_token.partition(":")
            if not sep:
                raise AssertionError(f"expected mapping entry, got {key_token!r}")
            index += 1
            rest = rest.strip()
            if rest:
                mapping[key] = _scalar(rest)
                continue
            nested, index = parse(index, indent + 1)
            mapping[key] = nested
        return mapping, index

    document, _ = parse(0, 0)
    assert isinstance(document, dict)
    return document


def test_compose_service_declares_env_file_dot_env() -> None:
    document = _parse_simple_yaml(COMPOSE_PATH.read_text(encoding="utf-8"))
    env_file = document["services"]["llm-compat-collector"]["env_file"]
    paths = env_file if isinstance(env_file, list) else [env_file]
    assert ".env" in paths


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
def test_compose_config_injects_collector_api_key(tmp_path: Path) -> None:
    work = tmp_path / "compose"
    work.mkdir()
    (work / "docker-compose.yml").write_text(
        COMPOSE_PATH.read_text(encoding="utf-8"), encoding="utf-8",
    )
    fake_key = "fake-collector-key-for-contract"
    (work / ".env").write_text(f"COLLECTOR_API_KEY={fake_key}\n", encoding="utf-8")
    result = subprocess.run(
        ["docker", "compose", "-f", str(work / "docker-compose.yml"), "config"],
        check=False,
        capture_output=True,
        text=True,
        cwd=work,
    )
    assert result.returncode == 0, result.stderr
    assert "COLLECTOR_API_KEY" in result.stdout
    assert fake_key in result.stdout
