import pytest

from emails import sem_email


@pytest.mark.parametrize(
    ("texto", "limpo"),
    [
        ("falhou para maria.silva+ong@exemplo.com.br, tente", "falhou para [e-mail], tente"),
        # Cortado no meio, no limite de letras de uma linha de log.
        ("falhou para maria.silva@exem", "falhou para [e-mail]"),
        ("falhou para maria.silva@", "falhou para [e-mail]"),
    ],
)
def test_email_some(texto, limpo):
    assert sem_email(texto) == limpo


@pytest.mark.parametrize(
    "pista", ["registro/ngo-service@sha256:0a1b2c", "http_requests_total @ 1798396965", "@channel"]
)
def test_pista_continua(pista):
    assert sem_email(pista) == pista
