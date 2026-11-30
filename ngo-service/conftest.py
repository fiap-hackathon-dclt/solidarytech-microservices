import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# O app conecta ao Postgres ao ser importado: o pool precisa ser falso antes do import.
os.environ.setdefault("DATABASE_URL", "postgresql://teste")
with patch("psycopg2.pool.SimpleConnectionPool"):
    import app as ngo_app


@pytest.fixture
def db(monkeypatch):
    cursor = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    pool = MagicMock()
    pool.getconn.return_value = conn
    monkeypatch.setattr(ngo_app, "pool", pool)
    return SimpleNamespace(pool=pool, conn=conn, cursor=cursor)


@pytest.fixture
def client():
    return ngo_app.app.test_client()
