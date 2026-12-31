import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

import perguntas
from alerta import traduzir
from aws import MEDIDAS, RECURSOS
from fila import Mensagem
from memoria import PODE_RESERVAR, Memoria
from modelo import SemModelo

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
    """Guarda as linhas, aplica a mesma condição da reserva e recusa os tipos que o DynamoDB recusa."""

    def __init__(self):
        self.linhas = {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        TypeSerializer().serialize(Item)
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

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues, ReturnValues):
        assert UpdateExpression == "ADD usd :valor"
        linha = self.linhas.setdefault((Key["PK"], Key["SK"]), {**Key, "usd": Decimal(0)})
        linha["usd"] += ExpressionAttributeValues[":valor"]
        return {"Attributes": {"usd": linha["usd"]}}

    def do_tipo(self, prefixo):
        return [linha for (pk, _), linha in self.linhas.items() if pk.startswith(prefixo)]


def etapa_medida(servico="donation-service", etapa="SQS/SendMessage", falhas=0, p95_ms=12.0, guardadas=120):
    return {"servico": servico, "etapa": etapa, "guardadas": guardadas, "falhas": falhas, "p95_ms": p95_ms}


NORMAIS = {
    "cpu_pct": 3.2,
    "conexoes": 4.0,
    "disco_livre_gb": 18.4,
    "memoria_livre_mb": 145.0,
    "esperando": 0.0,
    "mais_antiga_min": 0.0,
}


class AwsFalsa:
    """Nada mudou, e os bancos e as filas estão normais."""

    def __init__(self, responder):
        self._responder = responder
        self.entraram, self.faltou, self.pedidos = [], "", []
        self.estados = {"banco do donation": "available", "banco do ngo": "available"}
        self.series = {}
        self.aberta = mudanca_aws()

    def mudancas(self, desde):
        assert desde == INICIO - timedelta(hours=1)
        return self._responder("cloudtrail", (self.entraram, self.faltou))

    def mudanca(self, id):
        self.pedidos.append(id)
        return self._responder("cloudtrail", {**self.aberta, "pedido": '{"policyDocument": "dynamodb:Query"}'})

    def estado_do_banco(self, recurso):
        return self._responder("rds", self._responder(recurso, self.estados[recurso]))

    def medidas(self, recursos, desde, ate, periodo_s):
        self.pedidos.append((recursos, desde, ate, periodo_s))
        return self._responder("cloudwatch", {recurso: self._series(recurso) for recurso in recursos})

    def _series(self, recurso):
        # Como na AWS: a medida que não veio aparece vazia.
        medidas = MEDIDAS[RECURSOS[recurso][0]]
        normais = {m: [(AGORA - timedelta(minutes=minutos), NORMAIS[m]) for minutos in (80, 5)] for m in medidas}
        return {m: [] for m in medidas} | self.series.get(recurso, normais)


def mudanca_aws(minutos=20, **campos):
    return {
        "id": "0a1b2c3d-0000-4000-8000-00000000000a",
        "quando": (AGORA - timedelta(minutes=minutos)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "servico": "iam",
        "acao": "PutRolePolicy",
        "recurso": "role-eks-volunteer",
        "quem": "um usuário da conta",
        "falha": "",
        **campos,
    }


class FontesFalsas:
    """Tudo normal; cada teste troca só a resposta que interessa."""

    def __init__(self):
        self.trafego = dict.fromkeys(perguntas.SERVICOS, 95.0)
        self.erros = {}
        self.p95 = dict.fromkeys(perguntas.SERVICOS, 0.006)
        self.linhas = []
        self.etapas_agora = [etapa_medida()]
        self.etapas_antes = [etapa_medida()]
        self.achados = {}
        self.entraram = []
        self.execucoes = []
        self.aberta = {"versao": "247f0a8", "quando": "2026-12-24T22:09:45Z", "titulo": "Índice (PR #30)", "arquivos": []}
        self.abertos, self.titulos = [], {}
        self.resultado = []
        self.pedidos = []
        self.periodos = []
        self.objetos = {"deployments": [], "rollouts": [], "pods": [], "events": []}
        self.fora = {}
        self.aws = AwsFalsa(self._responder)

    def _responder(self, fonte, resposta):
        if fonte in self.fora:
            raise self.fora[fonte]
        return resposta

    def metricas(self, consulta, instante):
        por_consulta = {perguntas.TRAFEGO: self.trafego, perguntas.ERROS: self.erros, perguntas.P95: self.p95}
        return self._responder("thanos", por_consulta[consulta])

    def logs(self, desde, ate, servico="", so_erros=True):
        self.pedidos.append((servico, so_erros, AGORA - desde, AGORA - ate))
        return self._responder("loki", [(s, texto, AGORA) for s, texto in self.linhas])

    def series(self, consulta, desde, ate, passo_s):
        self.pedidos.append((consulta, ate - desde, passo_s))
        return self._responder("thanos", self.resultado)

    def etapas(self, servicos, desde, ate):
        assert servicos == perguntas.SERVICOS
        self.periodos.append((desde, ate))
        return self._responder("datadog", self.etapas_agora if ate == AGORA else self.etapas_antes)

    def traces(self, servico, desde, ate, so_erros):
        self.pedidos.append((servico, so_erros, AGORA - desde, AGORA - ate))
        return self._responder("datadog", self.achados)

    def mudancas(self, desde):
        assert desde == INICIO - timedelta(days=7)
        return self._responder("github", self.entraram)

    def terraform(self, desde):
        assert desde == INICIO - timedelta(hours=1)
        return self._responder("github", self.execucoes)

    def mudanca(self, repositorio, versao):
        self.pedidos.append((repositorio, versao))
        return self._responder("github", self.aberta)

    def abrir(self, repositorio, versao):
        self.abertos.append((repositorio, versao))
        titulo = f"{self.titulos.get(versao, 'feat: x')} (PR #{len(self.abertos)})"
        arquivos = [{"nome": "main.go", "mais": 1, "menos": 0, "diff": f"+ linha de {versao}"}]
        aberto = {"versao": versao, "quando": INICIO.isoformat(), "titulo": titulo, "arquivos": arquivos}
        return self._responder(versao, self._responder("github", aberto))

    def cluster(self, caminho):
        tipo = caminho.partition("?")[0].rpartition("/")[2]
        return self._responder(tipo, self.objetos[tipo])


DIAGNOSTICO = {
    "confianca": "media",
    "hipotese": "O banco recusou conexões.",
    "evidencias": ["41 erros de conexão desde 14h02"],
    "confirmar_antes": "Ver o estado do banco.",
    "prs": [],
    "reverter": "",
    "recomendacao": "Voltar a versão pelo gitops. Risco: perde a correção de ontem.",
    "correcao": "",
    "nao_consegui_ver": ["o banco, na AWS"],
}


def pedir(nome, /, **argumentos):
    return {"type": "function_call", "call_id": f"c-{nome}", "name": nome, "arguments": json.dumps(argumentos)}


def entregar(**mudancas):
    return [pedir("entregar_diagnostico", **{**DIAGNOSTICO, **mudancas})]


SEM_IA = SemModelo("a chave da OpenAI não está cadastrada")


class ModeloFalso:
    """Responde o roteiro, na ordem. O último se repete; um erro é levantado."""

    nome = "modelo-falso"

    def __init__(self, *roteiro):
        self.roteiro = list(roteiro)
        self.conversas, self.escolhas, self.prazos = [], [], []
        self.gasto, self.tokens = Decimal("0.01"), 1000

    def pedir(self, instrucoes, conversa, ferramentas, escolha, segundos):
        assert len(self.conversas) < 30, "a conversa com a IA não termina"
        self.conversas.append(list(conversa))
        self.escolhas.append(escolha)
        self.prazos.append(segundos)
        saida = self.roteiro.pop(0) if len(self.roteiro) > 1 else self.roteiro[0]
        if isinstance(saida, Exception):
            raise saida
        return saida


class Relogio:
    def __init__(self):
        self.agora = 1000.0

    def __call__(self):
        return self.agora


@pytest.fixture
def relogio(monkeypatch):
    novo = Relogio()
    monkeypatch.setattr(time, "monotonic", novo)
    return novo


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
