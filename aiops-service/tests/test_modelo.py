import io
import json
import threading
import time
from contextlib import nullcontext
from decimal import Decimal
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError

import pytest

import modelo as modulo
from modelo import IaFora, Modelo, SemTempo

PRECOS = {"entrada": Decimal("0.1"), "cache": Decimal("0.01"), "gravacao": Decimal("0.125"), "saida": Decimal("0.5")}
USO = {
    "input_tokens": 100_000,
    "input_tokens_details": {"cached_tokens": 60_000, "cache_write_tokens": 30_000},
    "output_tokens": 5_000,
}
BOA = {"status": "completed", "output": [{"type": "message"}], "usage": USO}


def erro(codigo, **detalhe):
    return HTTPError("https://api", codigo, "", {}, io.BytesIO(json.dumps({"error": detalhe}).encode()))


@pytest.fixture
def modelo(monkeypatch):
    def configurar(*respostas):
        fila, novo = list(respostas), Modelo("https://api/v1", "sk-chave-secreta", "luna", PRECOS, "medium")
        novo.enviados = []

        def urlopen(pedido, timeout):
            assert 0 < timeout <= 30
            novo.enviados.append(pedido)
            resposta = fila.pop(0)
            if isinstance(resposta, Exception):
                raise resposta
            return nullcontext(io.StringIO(json.dumps(resposta)))

        monkeypatch.setattr(modulo, "urlopen", urlopen)
        monkeypatch.setattr(modulo.time, "sleep", lambda s: None)
        return novo

    return configurar


def pedir(modelo):
    return modelo.pedir("instruções", [], [], "required", 30)


def test_pedido_sai_sem_guardar_a_conversa(modelo):
    m = modelo(BOA)

    assert pedir(m) == [{"type": "message"}]
    corpo = json.loads(m.enviados[0].data)
    assert corpo["store"] is False and corpo["model"] == "luna"
    assert m.enviados[0].full_url == "https://api/v1/responses"


def test_gasto_separa_o_que_veio_do_cache(modelo):
    m = modelo(BOA, BOA)
    pedir(m)
    pedir(m)

    # Cada uma: 10 mil a 0,10 + 60 mil a 0,01 + 30 mil a 0,125 + 5 mil a 0,50, por milhão.
    assert m.gasto == 2 * Decimal("0.00785")
    assert m.tokens == 210_000


@pytest.mark.parametrize(
    "passageiro",
    [erro(503, code="server_is_overloaded"), erro(429, type="rate_limit_error"), URLError("x"), IncompleteRead(b"")],
)
def test_erro_passageiro_tenta_de_novo(modelo, passageiro):
    m = modelo(passageiro, BOA)

    assert pedir(m)
    assert len(m.enviados) == 2


@pytest.mark.parametrize(
    ("definitivo", "motivo"),
    [
        (erro(429, type="insufficient_quota", code="credit_balance_exhausted"), "o crédito"),
        (erro(429, type="billing_error", code="project_spend_limit_exceeded"), "o crédito"),
        (erro(401, message="Incorrect API key provided: sk-chave"), "recusou a chave"),
        (erro(400, code="invalid_value"), "HTTP 400"),
    ],
)
def test_erro_definitivo_nao_insiste_nem_mostra_a_chave(modelo, caplog, definitivo, motivo):
    m = modelo(definitivo)

    with pytest.raises(IaFora, match=motivo) as falha:
        pedir(m)

    assert len(m.enviados) == 1
    assert "sk-chave" not in caplog.text + str(falha.value)


def test_desiste_na_terceira(modelo):
    m = modelo(erro(500), erro(500), erro(500), BOA)

    with pytest.raises(IaFora, match="HTTP 500"):
        pedir(m)


def test_resposta_incompleta_conta_o_gasto(modelo):
    m = modelo({**BOA, "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}})

    with pytest.raises(IaFora, match="max_output_tokens"):
        pedir(m)
    assert m.gasto > 0


def test_falha_da_openai_diz_o_motivo(modelo):
    m = modelo({"status": "failed", "error": {"code": "server_error"}, "usage": None, "output": []})

    with pytest.raises(IaFora, match="server_error"):
        pedir(m)


@pytest.mark.parametrize("uso", [None, {}, {**USO, "input_tokens_details": {"cached_tokens": None}}])
def test_uso_incompleto_nao_joga_a_resposta_fora(modelo, caplog, uso):
    m = modelo({**BOA, "usage": uso})

    assert pedir(m) == [{"type": "message"}]
    assert m.gasto > 0 if uso else "não contado" in caplog.text


def test_o_prazo_vale_para_o_pedido_inteiro(modelo, monkeypatch):
    # O urlopen conta o tempo por endereço: com dois mudos, ele levaria o dobro.
    m = modelo()
    monkeypatch.setattr(modulo, "urlopen", lambda *args, **kwargs: threading.Event().wait(2))
    comeco = time.monotonic()

    with pytest.raises(SemTempo):
        m.pedir("", [], [], "required", 0.1)

    assert time.monotonic() - comeco < 1


def test_tempo_esgotado_se_distingue_de_recusa(modelo):
    with pytest.raises(SemTempo):
        pedir(modelo(TimeoutError()))
