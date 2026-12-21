"""data.jv_db.local_env_path の設定読み込み・ローカル接続・秘密非漏洩・SSH経路不変のテスト。"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from config import JvDbConfig, load_config
from data.jv_db import JvDbConnectionError, JvDbReader


def _write_minimal_config(path: Path, jv_db_block: str) -> Path:
    cfg = path / "config.toml"
    cfg.write_text(
        f"""
[guard]
per_race_limit = 500
weekly_limit = 1000
loss_stop_threshold = 3000
bet_unit = 100
allowed_race_numbers = [11]

[data.jv_db]
{jv_db_block}
""",
        encoding="utf-8",
    )
    return cfg


def test_config_loads_local_env_path_relative_and_absolute(tmp_path):
    cfg_rel = _write_minimal_config(
        tmp_path,
        """
enabled = true
local_env_path = "secrets/db.env"
""",
    )
    loaded = load_config(cfg_rel)
    assert loaded.jv_db.local_env_path == tmp_path / "secrets" / "db.env"

    abs_target = tmp_path / "abs" / "db.env"
    cfg_abs = _write_minimal_config(
        tmp_path,
        f"""
enabled = true
local_env_path = "{abs_target}"
""",
    )
    loaded_abs = load_config(cfg_abs)
    assert loaded_abs.jv_db.local_env_path == abs_target

    cfg_default = _write_minimal_config(tmp_path, "enabled = true")
    assert load_config(cfg_default).jv_db.local_env_path is None


def test_config_still_rejects_password_when_local_env_path_set(tmp_path):
    cfg = _write_minimal_config(
        tmp_path,
        """
enabled = true
local_env_path = "db.env"
postgres_password = "DUMMY_SHOULD_BE_REJECTED"
""",
    )
    with pytest.raises(ValueError, match="パスワードは書けません"):
        load_config(cfg)


def test_local_env_connects_without_ssh_or_tunnel_when_port_open(tmp_path, monkeypatch):
    env_file = tmp_path / "db.env"
    env_file.write_text(
        'POSTGRES_USER="dummy_user"\nPOSTGRES_DB=dummy_db\nPOSTGRES_PASSWORD=\'DUMMY_PASS_VALUE\'\n',
        encoding="utf-8",
    )

    ssh_called = []

    def forbid_run(*args, **kwargs):
        ssh_called.append(args)
        raise AssertionError("subprocess/SSH must not be called when local_env_path is configured")

    connect_kwargs: dict[str, Any] = {}

    class DummyConn:
        def __init__(self):
            self.read_only = False
            self.closed = False

        def close(self):
            self.closed = True

    dummy_conn = DummyConn()

    def fake_connect(**kwargs):
        connect_kwargs.update(kwargs)
        return dummy_conn

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = fake_connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)

    reader = JvDbReader(
        JvDbConfig(
            enabled=True,
            host="127.0.0.1",
            port=5432,
            tunnel_script=None,
            local_env_path=env_file,
        ),
        port_open_fn=lambda h, p: True,
        run_fn=forbid_run,
    )

    conn = reader._open_connection()
    assert conn is dummy_conn
    assert ssh_called == []
    assert connect_kwargs["host"] == "127.0.0.1"
    assert connect_kwargs["port"] == 5432
    assert connect_kwargs["user"] == "dummy_user"
    assert connect_kwargs["dbname"] == "dummy_db"
    assert connect_kwargs["password"] == "DUMMY_PASS_VALUE"
    assert connect_kwargs["autocommit"] is True
    assert connect_kwargs["options"] == "-c default_transaction_read_only=on"
    assert dummy_conn.read_only is True


def test_local_env_missing_file_and_missing_keys_never_leak_values(tmp_path):
    # 1. File does not exist
    reader_missing = JvDbReader(
        JvDbConfig(enabled=True, local_env_path=tmp_path / "nonexistent.env"),
        port_open_fn=lambda h, p: True,
    )
    with pytest.raises(JvDbConnectionError, match="見つかりません"):
        reader_missing._open_connection()

    # 2. Missing POSTGRES_DB while POSTGRES_PASSWORD has a dummy secret value -> error lists only missing key name
    partial_env = tmp_path / "partial.env"
    partial_env.write_text(
        "POSTGRES_USER=dummy_reader\nPOSTGRES_PASSWORD=DUMMY_SECRET_NEVER_PRINT_ME\n",
        encoding="utf-8",
    )
    reader_partial = JvDbReader(
        JvDbConfig(enabled=True, local_env_path=partial_env),
        port_open_fn=lambda h, p: True,
    )
    with pytest.raises(JvDbConnectionError) as exc_info:
        reader_partial._open_connection()
    msg = str(exc_info.value)
    assert "POSTGRES_DB" in msg
    assert "POSTGRES_USER" not in msg
    assert "POSTGRES_PASSWORD" not in msg
    assert "DUMMY_SECRET_NEVER_PRINT_ME" not in msg
    assert "dummy_reader" not in msg


def test_local_env_connect_error_exposes_only_exception_type_name(tmp_path, monkeypatch):
    env_file = tmp_path / "db.env"
    env_file.write_text(
        "POSTGRES_USER=dummy_user\nPOSTGRES_DB=dummy_db\nPOSTGRES_PASSWORD=DUMMY_SECRET_PW_999\n",
        encoding="utf-8",
    )

    class FakePsycopgError(RuntimeError):
        pass

    def failing_connect(**kwargs):
        raise FakePsycopgError(f"auth failed for password={kwargs['password']}")

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = failing_connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)

    reader = JvDbReader(
        JvDbConfig(enabled=True, local_env_path=env_file),
        port_open_fn=lambda h, p: True,
    )
    with pytest.raises(JvDbConnectionError) as exc_info:
        reader._open_connection()
    msg = str(exc_info.value)
    assert "FakePsycopgError" in msg
    assert "DUMMY_SECRET_PW_999" not in msg


def test_remote_ssh_env_path_unchanged_when_local_env_path_unset(monkeypatch):
    ran_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        ran_cmds.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="POSTGRES_USER=remote_u\nPOSTGRES_DB=remote_d\nPOSTGRES_PASSWORD=DUMMY_REMOTE_PW\n",
            stderr="",
        )

    connect_kwargs: dict[str, Any] = {}

    class DummyConn:
        read_only = False

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = lambda **kw: (connect_kwargs.update(kw), DummyConn())[1]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)

    reader = JvDbReader(
        JvDbConfig(
            enabled=True,
            host="127.0.0.1",
            port=15432,
            tunnel_script=None,
            ssh_host="example-sv",
            remote_env_path="~/keiba-db/.env",
            local_env_path=None,
        ),
        port_open_fn=lambda h, p: True,
        run_fn=fake_run,
    )
    conn = reader._open_connection()
    assert conn.read_only is True
    assert len(ran_cmds) == 1
    assert ran_cmds[0][0] == "ssh"
    assert "example-sv" in ran_cmds[0]
    assert "cat ~/keiba-db/.env" in ran_cmds[0]
    assert connect_kwargs["user"] == "remote_u"
    assert connect_kwargs["dbname"] == "remote_d"
    assert connect_kwargs["password"] == "DUMMY_REMOTE_PW"
