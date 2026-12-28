import time

import pytest

from emails import sem_email


@pytest.mark.parametrize(
    ("texto", "limpo"),
    [
        ("falhou para maria.silva+ong@exemplo.com.br, tente", "falhou para [e-mail], tente"),
        # Cortado no meio, no limite de letras de uma linha de log.
        ("falhou para maria.silva@exem", "falhou para [e-mail]"),
        ("falhou para maria.silva@", "falhou para [e-mail]"),
        # Numa linha nova de um PR.
        ("dono:\n+maria.silva@exemplo.com.br", "dono:\n[e-mail]"),
        # Domínios que parecem versão, inteiros e cortados.
        ("maria@v8.exemplo.com.br", "[e-mail]"),
        ("maria@v3rde.exemplo.com.br", "[e-mail]"),
        ("maria@v3-x.exemplo.com.br", "[e-mail]"),
        ("maria@163.exemplo.com.br", "[e-mail]"),
        ("maria@163", "[e-mail]"),
    ],
)
def test_email_some(texto, limpo):
    assert sem_email(texto) == limpo


@pytest.mark.parametrize(
    "pista",
    [
        "registro/ngo-service@sha256:0a1b2c",
        "http_requests_total @ 1798396965",
        "@channel",
        "donation-service/main.go\n@@ -5,10 +5,14 @@ import (",
        "+@pytest.fixture",
        "-@app.route",
        "aws-actions/configure-aws-credentials@v6",
        "cd.yml@v3.0.0, no gitops",
        "voltar ao checkout@v4.",
    ],
)
def test_pista_continua(pista):
    assert sem_email(pista) == pista


@pytest.mark.parametrize("pedaco", ["a", "+", "a@v1.", "1."])
def test_texto_enorme_nao_trava(pedaco):
    comeco = time.monotonic()

    sem_email(pedaco * 100_000)

    assert time.monotonic() - comeco < 2


def test_email_some_em_qualquer_nivel():
    dado = {"maria@exemplo.com": [{"autor": "maria@exemplo.com"}, ("maria@exemplo.com", 2)], "total": 0.5, "erro": None}

    assert sem_email(dado) == {"[e-mail]": [{"autor": "[e-mail]"}, ["[e-mail]", 2]], "total": 0.5, "erro": None}
