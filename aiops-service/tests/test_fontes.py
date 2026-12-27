import io
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from urllib.error import HTTPError, URLError

import pytest

import fontes as modulo
from conftest import AGORA
from fontes import FonteFora, Fontes


@pytest.fixture
def responder(monkeypatch):
    def configurar(resposta):
        def urlopen(pedido, timeout, context=None):
            assert timeout == 10
            if isinstance(resposta, Exception):
                raise resposta
            return nullcontext(io.StringIO(resposta if isinstance(resposta, str) else json.dumps(resposta)))

        monkeypatch.setattr(modulo, "urlopen", urlopen)
        return Fontes("http://thanos", "http://loki", "http://cluster")

    return configurar


@pytest.mark.parametrize(
    ("erro", "motivo"),
    [
        (HTTPError("http://thanos", 503, "", {}, None), "HTTP 503"),
        (TimeoutError(), "não respondeu em 10 s"),
        (URLError(TimeoutError()), "não respondeu em 10 s"),
        (URLError(ConnectionRefusedError()), "sem conexão"),
        ("<html>", "resposta inválida"),
    ],
)
def test_falha_vira_um_motivo_legivel(responder, erro, motivo):
    with pytest.raises(FonteFora, match=motivo):
        responder(erro).metricas("up", AGORA)


def test_metricas_por_servico_sem_os_valores_que_nao_sao_numero(responder):
    series = [
        {"metric": {"exported_job": "solidarytech/ngo-service"}, "value": [0, "196"]},
        {"metric": {"exported_job": "solidarytech/donation-service"}, "value": [0, "NaN"]},
    ]

    assert responder({"data": {"result": series}}).metricas("up", AGORA) == {"ngo-service": 196.0}


def test_log_traz_a_linha_e_a_excecao(responder):
    grupo = {
        "stream": {"service_name": "analytics-service", "exception_message": "acesso negado"},
        "values": [["1000000000", "erro ao ler os totais"]],
    }

    linhas = responder({"data": {"result": [grupo]}}).logs(AGORA, AGORA)

    assert linhas == [("analytics-service", "erro ao ler os totais: acesso negado", datetime.fromtimestamp(1, UTC))]


def test_resposta_gigante_nao_enche_a_memoria(responder):
    with pytest.raises(FonteFora, match="10 MB"):
        responder("[" + " " * modulo.MAX_BYTES + "]").metricas("up", AGORA)
