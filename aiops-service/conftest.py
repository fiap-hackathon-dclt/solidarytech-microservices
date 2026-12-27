import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

import perguntas
from alerta import traduzir
from fila import Mensagem
from memoria import PODE_RESERVAR, Memoria

AGORA = datetime.now(UTC).replace(microsecond=0)
INICIO = AGORA - timedelta(minutes=15)

ALERTA = {
    "alerta": "donation-sonda",
    "titulo": "Sonda: não dá para doar",
    "estado": "firing",
    "severidade": "SEV1",
    "servico": "donation-service",
    "inicio": INICIO.isoformat(),
}


def mensagem(id="msg-1", **mudancas):
    return Mensagem(id=id, corpo=json.dumps({**ALERTA, **mudancas}), recibo=f"recibo-{id}")


class TabelaFalsa:
    """Guarda as linhas e aplica a mesma condição da reserva."""

    def __init__(self):
        self.linhas = {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        chave = (Item["PK"], Item["SK"])
        if ConditionExpression:
            assert ConditionExpression == PODE_RESERVAR
            atual, valores = self.linhas.get(chave), ExpressionAttributeValues
            livre = (
                atual is None
                or atual["reservado_em"] < valores[":uma_hora_atras"]
                or atual["mensagem"] == valores[":esta"]
            )
            if not livre:
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.linhas[chave] = Item

    def do_tipo(self, prefixo):
        return [linha for (pk, _), linha in self.linhas.items() if pk.startswith(prefixo)]


class FontesFalsas:
    """Tudo normal; cada teste troca só a resposta que interessa."""

    def __init__(self):
        self.trafego = dict.fromkeys(perguntas.SERVICOS, 95.0)
        self.erros = {}
        self.p95 = dict.fromkeys(perguntas.SERVICOS, 0.006)
        self.logs = []
        self.objetos = {"deployments": [], "pods": [], "events": []}
        self.fora = {}

    def _responder(self, fonte, resposta):
        if fonte in self.fora:
            raise self.fora[fonte]
        return resposta

    def metricas(self, consulta, instante):
        por_consulta = {perguntas.TRAFEGO: self.trafego, perguntas.ERROS: self.erros, perguntas.P95: self.p95}
        return self._responder("thanos", por_consulta[consulta])

    def erros_nos_logs(self, desde, ate):
        return self._responder("loki", self.logs)

    def cluster(self, caminho):
        tipo = caminho.partition("?")[0].rpartition("/")[2]
        return self._responder(tipo, self.objetos[tipo])


@pytest.fixture
def tabela():
    return TabelaFalsa()


@pytest.fixture
def memoria(tabela):
    return Memoria(tabela)


@pytest.fixture
def fontes():
    return FontesFalsas()


@pytest.fixture
def fila():
    fake = MagicMock()
    fake.receber.return_value = mensagem()
    return fake


@pytest.fixture
def slack():
    return MagicMock()


@pytest.fixture
def alerta():
    return traduzir(mensagem().corpo)
