import time

import pytest

from mascara import sem_segredo


@pytest.mark.parametrize(
    ("texto", "limpo"),
    [
        ("postgres://app:s3nh@forte@db.rds:5432/ngo", "postgres://app:[segredo]@db.rds:5432/ngo"),
        ("postgres://app:s3nha@db.rds:5432/ngo", "postgres://app:[segredo]@db.rds:5432/ngo"),
        ("DB_PASSWORD=abc123 user=app", "DB_PASSWORD=[segredo] user=app"),
        ('{"password": "duas palavras", "user": "app"}', '{"password": [segredo], "user": "app"}'),
        ("aws_secret_access_key = wJalrXUtnFEMI", "aws_secret_access_key = [segredo]"),
        ("credencial AKIAIOSFODNN7EXAMPLE recusada", "credencial [segredo] recusada"),
        ("Authorization: Bearer abc.def-123", "Authorization: Bearer [segredo]"),
        ("x eyJhbGciOi.eyJzdWIi.c2ln y", "x [segredo] y"),
        ("sk-proj-abcdefghij0123456789", "[segredo]"),
        ("https://hooks.slack.com/services/T0/B0/xyz", "[segredo]"),
    ],
)
def test_segredo_some(texto, limpo):
    assert sem_segredo(texto) == limpo


@pytest.mark.parametrize(
    "pista",
    [
        "password authentication failed for user app",
        "User: arn:aws:sts::123456789012:assumed-role/role-volunteer/1 is not authorized: dynamodb:PutItem",
        "The security token included in the request is expired",
        "dial tcp 192.0.2.10:5432: connect: connection refused",
        'secret "donation-db" not found',
        "http://ngo-service:8081/ngos/7",
        "registro/ngo-service@sha256:0a1b2c",
        "contato@anjosdepatas.org",
    ],
)
def test_pista_continua(pista):
    assert sem_segredo(pista) == pista


def test_segredo_some_em_qualquer_nivel():
    dado = {"a": [{"b": "token=abcdef"}], "n": 1, "v": None}

    assert sem_segredo(dado) == {"a": [{"b": "token=[segredo]"}], "n": 1, "v": None}


def test_mascarar_duas_vezes_nao_muda_nada():
    uma = sem_segredo("senha=abcdef postgres://a:b@c")

    assert sem_segredo(uma) == uma


@pytest.mark.parametrize(("pedaco", "vezes"), [("a", 1_000_000), (" ://", 1000), ("eyJ-", 20_000), ("token ", 40_000)])
def test_texto_enorme_nao_trava(pedaco, vezes):
    comeco = time.monotonic()

    sem_segredo(pedaco * vezes)

    assert time.monotonic() - comeco < 2
