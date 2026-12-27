import runpy
from unittest.mock import patch

import psycopg2
import pytest

import app as ngo_app


def start_app(error):
    with patch("psycopg2.pool.SimpleConnectionPool", side_effect=error), pytest.raises(SystemExit) as stop:
        runpy.run_path(ngo_app.__file__)
    return stop.value.code


def test_invalid_database_url_hides_password(caplog):
    password = "inventada%zz"
    error = psycopg2.ProgrammingError(f'invalid dsn: invalid percent-encoded token: "{password}"')

    assert start_app(error) == 1
    assert password not in caplog.text
    assert "DATABASE_URL inválida" in caplog.text


def test_database_unavailable_keeps_reason(caplog):
    error = psycopg2.OperationalError("connection refused")

    assert start_app(error) == 1
    assert "connection refused" in caplog.text
