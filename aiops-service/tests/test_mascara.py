import time

import pytest

from mascara import sem_ip_publico, sem_pessoa, sem_segredo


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
        "arn:aws:secretsmanager:us-east-1:123456789012:secret:solidarytech/db-Ab1",
        "arn:aws:secretsmanager:*:*:secret:solidarytech/*",
    ],
)
def test_pista_continua(pista):
    assert sem_segredo(pista) == pista


def test_segredo_some_em_qualquer_nivel():
    dado = {"a": [{"b": "token=abcdef"}], "n": 1, "v": None}

    assert sem_segredo(dado) == {"a": [{"b": "token=[segredo]"}], "n": 1, "v": None}


def test_nome_de_pessoa_some_em_qualquer_nivel():
    dado = {"userName": "nome.da.pessoa", "Principal": ["arn:aws:iam::123456789012:user/nome.da.pessoa"], "roleName": "role-x"}

    assert sem_pessoa(dado) == {"userName": "[usuário]", "Principal": ["arn:aws:iam::123456789012:user/[usuário]"], "roleName": "role-x"}


def test_mascarar_duas_vezes_nao_muda_nada():
    uma = sem_segredo("senha=abcdef postgres://a:b@c")

    assert sem_segredo(uma) == uma


@pytest.mark.parametrize(("pedaco", "vezes"), [("a", 1_000_000), (" ://", 1000), ("eyJ-", 20_000), ("token ", 40_000)])
def test_texto_enorme_nao_trava(pedaco, vezes):
    comeco = time.monotonic()

    sem_segredo(pedaco * vezes)

    assert time.monotonic() - comeco < 2


@pytest.mark.parametrize(
    ("texto", "limpo"),
    [
        ("liberou 200.150.10.20/32 no ALB", "liberou [ip]/32 no ALB"),
        ('"cidrIpv6": "2804:14c:1:2::7/128"', '"cidrIpv6": "[ip]/128"'),
        ("10.10.0.0/16, 172.16.0.1, 192.168.1.1 e 0.0.0.0/0", "10.10.0.0/16, 172.16.0.1, 192.168.1.1 e 0.0.0.0/0"),
        ("às 14:02:11, versão 1.2.3.4.5, 999.1.1.1", "às 14:02:11, versão 1.2.3.4.5, 999.1.1.1"),
        ("arn:aws:iam::123456789012:role/x", "arn:aws:iam::123456789012:role/x"),
        ("200.150.10.20:443", "[ip]:443"),
        ("ip:200.150.10.20", "ip:[ip]"),
        (r'"origem\n200.150.10.20"', r'"origem\n[ip]"'),
        ("regra_200.150.10.20", "regra_[ip]"),
        ("Saiu de 200.150.10.20.", "Saiu de [ip]."),
        ("::ffff:200.150.10.20", "::ffff:[ip]"),
        ("versão v1.32.0.1 e 11.2.3.4.5", "versão v1.32.0.1 e 11.2.3.4.5"),
    ],
)
def test_so_o_ip_publico_some(texto, limpo):
    assert sem_ip_publico(texto) == limpo


def test_procurar_ip_num_texto_enorme_nao_trava():
    comeco = time.monotonic()

    for pedaco in ("a:", "1.", "::", "ab"):
        sem_ip_publico(pedaco * 200_000)

    assert time.monotonic() - comeco < 5
