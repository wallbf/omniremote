import json
import os
from pathlib import Path
import stat

import pytest

from omniremote.errors import ConfigError
from omniremote.migrate import migrate_legacy

STATIC = "F1:22:33:44:55:66"
IRK = bytes(range(16))
KEYS = {STATIC: {"peer": {"ltk": "synthetic-not-a-real-key"}}}
CCCD = {STATIC: {"18": "0100", "21": "0000"}}


def source_dirs(tmp_path):
    source = tmp_path / "legacy"
    source.mkdir()
    (source / "bumble-keys.json").write_text(json.dumps(KEYS), encoding="utf-8")
    (source / "bumble-irk.bin").write_bytes(IRK)
    (source / "bumble-cccd.json").write_text(json.dumps(CCCD), encoding="utf-8")
    (source / "static-addr").write_text(STATIC + "\n", encoding="utf-8")
    return source, tmp_path / "new"


def test_migrates_all_files_losslessly_and_privately(tmp_path):
    source, target = source_dirs(tmp_path)
    result = migrate_legacy(source, target)
    destination = target / "ble"
    assert result["ok"] is True
    assert (destination / "bumble-keys.json").read_bytes() == (source / "bumble-keys.json").read_bytes()
    assert (destination / "bumble-irk.bin").read_bytes() == IRK
    assert (destination / "bumble-cccd.json").read_bytes() == (source / "bumble-cccd.json").read_bytes()
    assert (destination / "static-addr").read_text().strip() == STATIC
    if os.name == "posix":
        for name in ("bumble-keys.json", "bumble-irk.bin", "bumble-cccd.json", "static-addr"):
            assert stat.S_IMODE((destination / name).stat().st_mode) == 0o600
        assert stat.S_IMODE(destination.stat().st_mode) == 0o700
    serialized = json.dumps(result)
    assert "synthetic-not-a-real-key" not in serialized
    assert IRK.hex() not in serialized


def test_optional_files_may_be_absent(tmp_path):
    source, target = source_dirs(tmp_path)
    (source / "bumble-irk.bin").unlink()
    (source / "bumble-cccd.json").unlink()
    result = migrate_legacy(source, target)
    assert {item["file"] for item in result["files"]} == {
        "bumble-keys.json", "static-addr"
    }


def test_required_files_missing(tmp_path):
    source, target = source_dirs(tmp_path)
    (source / "static-addr").unlink()
    with pytest.raises(ConfigError, match="static-addr"):
        migrate_legacy(source, target)


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("bumble-irk.bin", b"short"),
        ("static-addr", b"00:11:22:33:44:55\n"),
        ("bumble-keys.json", b"[]"),
        ("bumble-cccd.json", b'{"x": {"1": "0300"}}'),
    ],
)
def test_invalid_legacy_data_is_rejected_before_writing(tmp_path, name, data):
    source, target = source_dirs(tmp_path)
    (source / name).write_bytes(data)
    with pytest.raises(ConfigError):
        migrate_legacy(source, target)
    assert not (target / "ble").exists()


def test_existing_different_file_requires_force(tmp_path):
    source, target = source_dirs(tmp_path)
    migrate_legacy(source, target)
    (source / "static-addr").write_text("C1:22:33:44:55:66\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="force"):
        migrate_legacy(source, target)
    result = migrate_legacy(source, target, force=True)
    assert any(item["action"] == "replaced" for item in result["files"])
    assert (target / "ble" / "static-addr").read_text().strip() == "C1:22:33:44:55:66"


def test_dry_run_writes_nothing(tmp_path):
    source, target = source_dirs(tmp_path)
    result = migrate_legacy(source, target, dry_run=True)
    assert result["dry_run"] is True
    assert not (target / "ble").exists()
