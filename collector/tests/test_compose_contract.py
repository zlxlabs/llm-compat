from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

COMPOSE_PATH = Path(__file__).resolve().parents[1] / "docker-compose.yml"


def test_compose_service_declares_optional_dot_env() -> None:
    text = COMPOSE_PATH.read_text(encoding="utf-8")
    assert "    env_file:\n      - path: .env\n        required: false\n" in text


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
@pytest.mark.parametrize("has_dotenv", [True, False], ids=["with-dotenv", "without-dotenv"])
def test_compose_config_resolves_optional_dot_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_dotenv: bool
) -> None:
    monkeypatch.delenv("COLLECTOR_API_KEY", raising=False)
    compose_path = tmp_path / COMPOSE_PATH.name
    shutil.copyfile(COMPOSE_PATH, compose_path)
    fake_key = "collector-compose-test-key"
    if has_dotenv:
        (tmp_path / ".env").write_text(f"COLLECTOR_API_KEY={fake_key}\n", encoding="utf-8")

    result = subprocess.run(
        [
            "docker", "compose", "--project-directory", str(tmp_path),
            "-f", str(compose_path), "config", "--format", "json",
        ],
        check=False,
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    service = json.loads(result.stdout)["services"]["llm-compat-collector"]
    if has_dotenv:
        assert service["environment"]["COLLECTOR_API_KEY"] == fake_key
    else:
        assert "COLLECTOR_API_KEY" not in service.get("environment", {})
