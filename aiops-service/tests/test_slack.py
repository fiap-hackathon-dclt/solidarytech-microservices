from datetime import timedelta
from urllib.error import HTTPError, URLError

import pytest

import perguntas
import slack
from conftest import AGORA
from fontes import FonteFora

WEBHOOK = "https://hooks.exemplo/segredo"


def montar(alerta, fontes):
    return slack.montar(alerta, perguntas.fazer(alerta, fontes, AGORA), AGORA)


def test_mensagem_com_tudo_normal(alerta, fontes):
    texto = montar(alerta, fontes)

    assert "*donation-service:* 0% de erro (antes 0%), 95 pedidos/min (antes 95), p95 de 6 ms (antes 6 ms)" in texto
    assert "*Vizinhos normais:* ngo, volunteer, analytics" in texto
    assert "*Logs:* nenhum erro na última hora" in texto
    assert "nenhum deploy na última hora, nenhum reinício" in texto
    assert texto.endswith("_Quem confirma o diagnóstico é o analista._")


def test_vizinho_com_erro_sai_da_lista_de_normais(alerta, fontes):
    fontes.erros = {"ngo-service": 47.5}

    texto = montar(alerta, fontes)

    assert "*ngo-service:* 50% de erro" in texto
    assert "*Vizinhos normais:* volunteer, analytics" in texto


def test_servico_do_alerta_vem_primeiro_mesmo_sem_trafego(alerta, fontes):
    fontes.trafego = {"ngo-service": 196.0}

    linhas = montar(alerta, fontes).splitlines()

    assert linhas[1] == "*donation-service:* nenhum pedido agora"


def test_fonte_fora_aparece_no_que_nao_consegui_ver(alerta, fontes):
    fontes.fora = {"thanos": FonteFora("HTTP 503"), "loki": FonteFora("sem conexão")}

    texto = montar(alerta, fontes)

    assert "*Não consegui ver:* Thanos: HTTP 503; Thanos, 1 h antes do alerta: HTTP 503; Loki: sem conexão" in texto
    assert "*Logs:*" not in texto


def test_log_nao_consegue_chamar_o_canal(alerta, fontes):
    fontes.linhas = [("ngo-service", "falhou <!channel>\nna linha 2")]

    texto = montar(alerta, fontes)

    assert "<!channel>" not in texto
    assert "falhou &lt;!channel&gt; na linha 2" in texto


def test_alerta_de_ontem_mostra_o_dia(alerta):
    assert " de " in slack._desde(AGORA - timedelta(days=1), AGORA)
    assert " de " not in slack._desde(AGORA, AGORA)


def test_endereco_quebrado_nao_aparece_no_erro():
    with pytest.raises(slack.SlackRecusou) as recusa:
        slack.enviar("https://hooks.exemplo/seg redo", "texto")

    assert "redo" not in str(recusa.value)
    assert recusa.value.__context__ is None


@pytest.mark.parametrize(
    "erro", [HTTPError(WEBHOOK, 403, "", {}, None), URLError("sem rota"), ValueError(f"unknown url type: {WEBHOOK}")]
)
def test_recusa_do_slack_nao_mostra_o_endereco(monkeypatch, erro):
    def urlopen(*args, **kwargs):
        raise erro

    monkeypatch.setattr(slack, "urlopen", urlopen)

    with pytest.raises(slack.SlackRecusou) as recusa:
        slack.enviar(WEBHOOK, "texto")

    assert "segredo" not in str(recusa.value)
    assert recusa.value.__context__ is None
