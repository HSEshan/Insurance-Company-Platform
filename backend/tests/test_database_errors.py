"""What a failed statement or a stopping container leaves behind."""

import importlib.util
import json
import re
from pathlib import Path

import pytest
from sqlalchemy.exc import DBAPIError

from app.core import database
from app.core.config import settings


@pytest.mark.parametrize(("env", "hidden"), [("production", True), ("development", False)])
def test_database_errors_hide_values_in_production(monkeypatch, env, hidden) -> None:
    spec = importlib.util.spec_from_file_location("database_copy", database.__file__)
    copy = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(settings, "APP_ENV", env)
    spec.loader.exec_module(copy)
    error = DBAPIError(
        "INSERT INTO chat_messages (body) VALUES ($1)",
        ("a private message",),
        Exception("connection lost"),
        hide_parameters=copy.engine.sync_engine.hide_parameters,
    )
    assert ("a private message" not in str(error)) == hidden


def test_the_server_gets_the_stop_signal() -> None:
    dockerfile = (Path(__file__).parents[1] / "Dockerfile").read_text(encoding="utf-8")
    [command] = re.findall(r"^CMD (.+)$", dockerfile, re.M)
    shell, flag, script = json.loads(command)
    assert (shell, flag) == ("sh", "-c")
    assert script.split("&&")[-1].strip().startswith("exec uvicorn ")
