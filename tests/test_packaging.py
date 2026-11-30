import json
from pathlib import Path
import zipfile

import pytest
import yaml

from scripts.make_addon_context import build_context

ROOT = Path(__file__).resolve().parent.parent


def load_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_repository_and_addon_manifests():
    repository = load_yaml(ROOT / "repository.yaml")
    assert repository["name"]
    assert repository["url"].startswith("https://")
    assert repository["maintainer"]

    addon = load_yaml(ROOT / "addon" / "config.yaml")
    assert addon["slug"] == "omniremote"
    assert addon["boot"] == "auto"
    assert addon["watchdog"] == "http://[HOST]:8787/v1/health"
    assert addon["host_network"] is True
    assert addon["map"] == ["share:rw"]
    assert "ports" not in addon
    assert addon["arch"] == ["aarch64", "amd64"]
    assert "NET_ADMIN" in addon["privileged"]
    assert "SYS_RAWIO" in addon["privileged"]
    assert addon["devices"] == ["/dev/bus/usb"]
    schema = addon["schema"]
    for key in ("device_name", "adapter", "http_listen", "unix_socket", "devices"):
        assert key in schema
    assert addon["options"]["http_listen"] == "127.0.0.1:8787"
    assert addon["options"]["devices"] == []

    build = load_yaml(ROOT / "addon" / "build.yaml")
    assert set(build["build_from"]) == {"aarch64", "amd64"}
    assert build["build_from"] == {
        "aarch64": "ghcr.io/home-assistant/aarch64-base-debian:bookworm",
        "amd64": "ghcr.io/home-assistant/amd64-base-debian:bookworm",
    }


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_addon_translations_cover_options(language):
    data = load_yaml(ROOT / "addon" / "translations" / f"{language}.yaml")
    for key in (
        "device_name", "adapter", "http_listen", "unix_socket",
        "legacy_chip_compat", "pair_window", "devices",
    ):
        assert data["configuration"][key]["name"]
        assert data["configuration"][key]["description"]


def test_docker_and_run_assets():
    root_docker = (ROOT / "Dockerfile").read_text()
    assert root_docker.startswith("FROM python:3.12-slim-bookworm")
    assert "apt-get install -y --no-install-recommends bluez dbus libusb-1.0-0" in root_docker
    compose = load_yaml(ROOT / "docker-compose.example.yaml")
    service = compose["services"]["omniremote"]
    assert service["network_mode"] == "host"
    assert "./data:/data" in service["volumes"]
    addon_docker = (ROOT / "addon" / "Dockerfile").read_text()
    assert "COPY . /app" in addon_docker
    assert "/app/wheels/omniremote-*.whl" in addon_docker
    assert "bumble==0.0.236" in addon_docker
    assert "apt-get install -y --no-install-recommends python3 python3-pip bluez dbus libusb-1.0-0" in addon_docker
    assert "ENTRYPOINT []" in addon_docker
    assert "rm -rf /var/lib/apt/lists/*" in addon_docker
    assert "apk " not in addon_docker
    assert "build-base" not in addon_docker
    run = (ROOT / "addon" / "run.sh").read_text()
    assert "omniremote.addon_options" in run
    assert "omniremote serve" in run


def test_example_config_is_valid():
    from omniremote.config import load_config

    config = load_config(ROOT / "examples" / "config.example.yaml")
    assert config.devices[0].driver == "xiaomi_tv"
    assert config.api.http_listen == "127.0.0.1:8787"


def test_addon_context_contains_package_and_manifests(tmp_path):
    target = build_context(tmp_path / "context")
    assert list((target / "wheels").glob("omniremote-*.whl"))
    assert (target / "Dockerfile").exists()
    assert (target / "run.sh").exists()


def test_addon_wheel_matches_checked_in_source():
    wheels = list((ROOT / "addon" / "wheels").glob("omniremote-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as archive:
        names = set(archive.namelist())
        for source in (ROOT / "omniremote").rglob("*.py"):
            relative = source.relative_to(ROOT).as_posix()
            assert relative in names, f"{relative} missing from add-on wheel"
            assert archive.read(relative) == source.read_bytes(), (
                f"{relative} is stale; run python scripts/build_addon_wheel.py"
            )
        metadata = next(name for name in names if name.endswith(".dist-info/METADATA"))
        text = archive.read(metadata).decode()
        assert "Version: 0.1.0" in text


def test_readme_and_license_are_bilingual_and_mit():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "中文说明" in readme
    assert "Quick start" in readme
    license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert license_text.startswith("MIT License")
    assert "WITHOUT WARRANTY" in license_text


def test_no_site_specific_values_are_embedded():
    forbidden = [
        ".".join(("192", "168", "90", "179")),
        ":".join(("54", "F2", "9F", "53", "CC", "69")),
        "".join(("seen", "zus")),
        "".join(("HA", "-Remote")),
        ":".join(("E3", "00", "7A", "BB", "C0", "55")),
    ]
    allowed_suffixes = {".py", ".yaml", ".yml", ".json", ".md", ".toml", ".sh", ".txt"}
    ignored = {".git", ".handoff", ".reference", "__pycache__", ".pytest_cache",
               "build", ".venv", "venv", "node_modules"}
    hits = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in allowed_suffixes:
            continue
        if any(part in ignored for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for value in forbidden:
            if value.lower() in text.lower():
                hits.append((str(path.relative_to(ROOT)), value))
    assert hits == []


def test_pyproject_declares_console_script_and_ble_extra():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'omniremote = "omniremote.cli:main"' in text
    assert 'ble = ["bumble==0.0.236"]' in text
