import io
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from urllib.error import HTTPError, URLError
from urllib.parse import unquote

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


VAZOU = "login recusado, password=Inventada123"
UM_LOG = {"data": {"result": [{"stream": {"exception_message": VAZOU}, "values": [["0", VAZOU]]}]}}


@pytest.mark.parametrize(
    ("resposta", "consultar"),
    [
        (UM_LOG, lambda f: f.logs(AGORA, AGORA)),
        ({"data": {"result": [{"metric": {"erro": VAZOU}, "values": []}]}}, lambda f: f.series("up", AGORA, AGORA, 60)),
        ({"items": [{"message": VAZOU}]}, lambda f: f.cluster("/eventos")),
    ],
)
def test_segredo_sai_antes_de_qualquer_uso(responder, resposta, consultar):
    lido = str(consultar(responder(resposta)))

    assert "[segredo]" in lido and "Inventada123" not in lido


def test_segredo_sai_tambem_do_texto_do_erro(responder):
    erro = HTTPError("http://thanos", 400, "", {}, io.BytesIO(json.dumps({"error": VAZOU}).encode()))

    with pytest.raises(FonteFora, match=r"HTTP 400: .*\[segredo\]") as falha:
        responder(erro).series("up", AGORA, AGORA, 60)

    assert "Inventada123" not in str(falha.value)


@pytest.mark.parametrize("servico", ["", "ngo-service"])
def test_logs_so_do_nosso_namespace(monkeypatch, servico):
    enderecos = []
    monkeypatch.setattr(modulo, "_buscar", lambda url: enderecos.append(unquote(url)) or {"data": {"result": []}})

    Fontes("http://thanos", "http://loki", "http://cluster").logs(AGORA, AGORA, servico)

    assert 'service_namespace="solidarytech"' in enderecos[0]
