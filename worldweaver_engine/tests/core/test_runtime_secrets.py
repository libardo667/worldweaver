"""The production ASGI boundary fails before any migrations or requests."""

import os
import subprocess
import sys
from pathlib import Path

import jwt
import pytest

from scripts import dev
from src.config import Settings, settings
from src.services import auth_service, identity_crypto

SIGNING = "signing-only-" * 4
ENCRYPTION = "encryption-only-" * 4


@pytest.mark.parametrize(
    "signing,encryption,missing",
    [
        (None, ENCRYPTION, "WW_JWT_SECRET"),
        ("    ", ENCRYPTION, "WW_JWT_SECRET"),
        (" CHANGE_ME_IN_PRODUCTION ", ENCRYPTION, "WW_JWT_SECRET"),
        (SIGNING, None, "WW_DATA_ENCRYPTION_KEY"),
        (SIGNING, " ", "WW_DATA_ENCRYPTION_KEY"),
        (SIGNING, SIGNING, "WW_DATA_ENCRYPTION_KEY"),
    ],
)
def test_startup_rejects_missing_or_shared_keys(
    monkeypatch, signing, encryption, missing
):
    import main

    monkeypatch.setattr(settings, "allow_insecure_dev", False)
    monkeypatch.setattr(settings, "jwt_secret", signing or "")
    monkeypatch.setattr(settings, "data_encryption_key", encryption)
    with pytest.raises(RuntimeError, match=missing):
        main._validate_runtime_settings()


def test_no_asgi_app_without_keys_even_if_lifespan_disabled(tmp_path):
    env = os.environ.copy()
    for name in ("WW_ALLOW_INSECURE_DEV", "WW_JWT_SECRET", "WW_DATA_ENCRYPTION_KEY"):
        env.pop(name, None)
    env["WW_DB_PATH"] = str(tmp_path / "empty.db")
    result = subprocess.run(
        [sys.executable, "-c", "from main import app"],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "RuntimeError: Set WW_JWT_SECRET" in result.stderr


@pytest.mark.parametrize("dev_mode", [True, False])
async def test_real_startup_with_dev_opt_in_or_separate_keys(monkeypatch, dev_mode):
    import main

    monkeypatch.setenv("WW_ALLOW_INSECURE_DEV", str(dev_mode))
    if not dev_mode:
        monkeypatch.setenv("WW_JWT_SECRET", SIGNING)
        monkeypatch.setenv("WW_DATA_ENCRYPTION_KEY", ENCRYPTION)
    config = Settings(_env_file=None, SHARD_TYPE="world")
    monkeypatch.setattr(main, "settings", config)
    monkeypatch.setattr(auth_service, "settings", config)
    async with main.lifespan(main.app):
        token = auth_service.create_access_token("actor")
        assert auth_service.decode_token_subject(token).subject == "actor"
        expired = jwt.encode(
            {"sub": "actor", "exp": 1}, config.jwt_secret, algorithm="HS256"
        )
        assert auth_service.decode_token_subject(expired) is None


def test_backend_dev_flag_stays_on_loopback(monkeypatch, tmp_path):
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    launched = []
    monkeypatch.setattr(dev, "_run", lambda cmd, env: launched.append((cmd[-2:], env)))
    monkeypatch.setattr(sys, "argv", ["dev.py", "backend", "--allow-insecure-dev"])
    dev.main()
    assert (tmp_path / "db").is_dir()
    assert launched == [(["--host", "127.0.0.1"], {"WW_ALLOW_INSECURE_DEV": "true"})]
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--lan"])
    with pytest.raises(SystemExit):
        dev.main()
    assert len(launched) == 1
    monkeypatch.setattr(sys, "argv", ["dev.py", "backend", "--lan"])
    dev.main()
    assert launched[-1] == (["--host", "0.0.0.0"], {"WW_ALLOW_INSECURE_DEV": "false"})


def test_backend_loads_database_settings_before_import(monkeypatch, tmp_path):
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    local = tmp_path / ".env"
    local.write_text("WW_DB_PATH=local.db\n")
    launched = []
    monkeypatch.setattr(dev, "_run", lambda cmd: launched.append(cmd))
    monkeypatch.setattr(sys, "argv", ["dev.py", "backend"])
    dev.main()
    assert launched[-1][-2:] == ["--env-file", str(local)]
    assert (tmp_path / "db").is_dir()
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    dev.main()
    assert "--env-file" not in launched[-1]


def test_startup_migrations_do_not_search_for_another_env(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("WW_", "PYTEST"))}
    env.pop("DATABASE_URL", None)
    env.update(WW_ALLOW_INSECURE_DEV="true", WW_DB_PATH=str(tmp_path / "engine.db"))
    code = """
import main
import dotenv
from sqlalchemy import inspect
from src.database import engine

def parent_env():
    import os
    os.environ["WW_DB_PATH"] = os.environ["WW_DB_PATH"] + ".other"

dotenv.load_dotenv = parent_env
main._run_migrations()
assert "world_nodes" in inspect(engine).get_table_names()
"""
    subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[2],
        env={**env, "PYTHON_DOTENV_DISABLED": "1"},
        timeout=60,
        check=True,
    )


def test_cached_cipher_cannot_restore_production_fallback(monkeypatch):
    monkeypatch.setattr(settings, "jwt_secret", SIGNING)
    monkeypatch.setattr(settings, "data_encryption_key", None)
    monkeypatch.setattr(settings, "allow_insecure_dev", True)
    legacy = identity_crypto.encrypt_text("fixture")
    monkeypatch.setattr(settings, "allow_insecure_dev", False)
    with pytest.raises(RuntimeError, match="WW_DATA_ENCRYPTION_KEY"):
        identity_crypto.decrypt_text(legacy)

    # A legacy deployment can read existing values by moving the old private
    # signing material to encryption only and issuing a new signing key.
    monkeypatch.setattr(settings, "jwt_secret", "replacement-" * 4)
    monkeypatch.setattr(settings, "data_encryption_key", SIGNING)
    assert identity_crypto.decrypt_text(legacy) == "fixture"
    monkeypatch.setattr(settings, "data_encryption_key", ENCRYPTION)
    replacement = identity_crypto.encrypt_text("fixture")
    assert identity_crypto.decrypt_text(replacement) == "fixture"
    assert identity_crypto.decrypt_text(legacy) is None
