import json
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from conftest import mensagem
from main import OBRIGATORIAS, main, processar
from memoria import HORA, Memoria
from slack import SlackRecusou


def test_alerta_novo_vai_ao_slack_grava_e_apaga(fila, memoria, fontes, slack, tabela):
    processar(fila, memoria, fontes, slack)

    slack.assert_called_once()
    assert "não dá para doar" in slack.call_args.args[0]
    assert len(tabela.do_tipo("ANALISE#msg-1")) == 6
    assert len(tabela.do_tipo("MES#")) == 1
    fila.apagar.assert_called_once()


def test_fila_vazia_termina_sem_fazer_nada(fila, memoria, fontes, slack):
    fila.receber.return_value = None

    processar(fila, memoria, fontes, slack)

    slack.assert_not_called()
    fila.apagar.assert_not_called()


def test_alerta_repetido_e_apagado_sem_analise(fila, memoria, fontes, slack):
    processar(fila, memoria, fontes, slack)
    fila.receber.return_value = mensagem("msg-2")

    processar(fila, memoria, fontes, slack)

    slack.assert_called_once()
    assert fila.apagar.call_count == 2


def test_alerta_diferente_sempre_e_analisado(fila, memoria, fontes, slack):
    processar(fila, memoria, fontes, slack)
    fila.receber.return_value = mensagem("msg-2", alerta="donation-sonda-caminho")

    processar(fila, memoria, fontes, slack)

    assert slack.call_count == 2


def test_mesmo_alerta_volta_a_ser_analisado_depois_de_uma_hora(fila, memoria, fontes, slack, tabela):
    processar(fila, memoria, fontes, slack)
    tabela.linhas[("ALERTA#donation-sonda", "CONTROLE")]["reservado_em"] -= HORA + 60
    fila.receber.return_value = mensagem("msg-2")

    processar(fila, memoria, fontes, slack)

    assert slack.call_count == 2


def test_slack_recusando_deixa_a_mensagem_na_fila(fila, memoria, fontes, slack, tabela):
    slack.side_effect = SlackRecusou("HTTP 500")

    with pytest.raises(SlackRecusou):
        processar(fila, memoria, fontes, slack)

    fila.apagar.assert_not_called()
    assert tabela.do_tipo("ANALISE#") == []


def test_nova_tentativa_da_mesma_mensagem_e_analisada(fila, memoria, fontes, slack):
    slack.side_effect = [SlackRecusou("HTTP 500"), None]
    with pytest.raises(SlackRecusou):
        processar(fila, memoria, fontes, slack)

    processar(fila, memoria, fontes, slack)

    assert slack.call_count == 2
    fila.apagar.assert_called_once()


def test_volta_ao_normal_e_apagada_sem_analise(fila, memoria, fontes, slack, tabela):
    fila.receber.return_value = mensagem(estado="resolved")

    processar(fila, memoria, fontes, slack)

    slack.assert_not_called()
    assert tabela.linhas == {}
    fila.apagar.assert_called_once()


@pytest.mark.parametrize("corpo", ["não é json", json.dumps({"alerta": "sem os outros campos"})])
def test_mensagem_ilegivel_fica_na_fila(fila, memoria, fontes, slack, corpo):
    fila.receber.return_value = MagicMock(corpo=corpo)

    with pytest.raises((ValueError, KeyError)):
        processar(fila, memoria, fontes, slack)

    fila.apagar.assert_not_called()


@pytest.mark.parametrize(
    "erro",
    [
        ClientError({"Error": {"Code": "AccessDeniedException"}}, "PutItem"),
        EndpointConnectionError(endpoint_url="https://dynamodb"),
    ],
)
def test_tabela_fora_do_ar_nao_segura_o_aviso(fila, fontes, slack, erro):
    tabela = MagicMock()
    tabela.put_item.side_effect = erro

    processar(fila, Memoria(tabela), fontes, slack)

    slack.assert_called_once()
    fila.apagar.assert_called_once()


def test_variavel_faltando_diz_qual(monkeypatch, caplog):
    for nome in OBRIGATORIAS:
        monkeypatch.setenv(nome, "x")
    monkeypatch.delenv("LOKI_URL")

    with pytest.raises(SystemExit):
        main()

    assert "LOKI_URL" in caplog.text
    assert "THANOS_URL" not in caplog.text
