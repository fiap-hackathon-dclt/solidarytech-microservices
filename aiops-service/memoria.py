import json
import logging
from datetime import timedelta, timezone

from botocore.exceptions import BotoCoreError, ClientError

from emails import sem_email

log = logging.getLogger(__name__)

BRASILIA = timezone(timedelta(hours=-3))
HORA = 3600
DIA = 24 * HORA

# O último trecho deixa passar a nova tentativa da mesma mensagem; sem ele, o alerta se perderia.
PODE_RESERVAR = "attribute_not_exists(PK) OR reservado_em < :uma_hora_atras OR mensagem = :esta"

EM_JSON = ("resposta", "diagnostico")


class Memoria:
    def __init__(self, tabela):
        self._tabela = tabela

    def reservar(self, alerta, mensagem_id, agora):
        segundos = int(agora.timestamp())
        try:
            self._tabela.put_item(
                Item={
                    "PK": f"ALERTA#{alerta.nome}",
                    "SK": "CONTROLE",
                    "reservado_em": segundos,
                    "mensagem": mensagem_id,
                    "expira_em": segundos + 2 * DIA,
                },
                ConditionExpression=PODE_RESERVAR,
                ExpressionAttributeValues={":uma_hora_atras": segundos - HORA, ":esta": mensagem_id},
            )
        except ClientError as erro:
            if erro.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            log.exception("Tabela não aceitou a reserva; o alerta será analisado mesmo assim")
        except BotoCoreError:
            log.exception("Tabela fora do ar; o alerta será analisado mesmo assim")
        return True

    def somar_gasto(self, valor):
        """Devolve o total já gasto com a IA, ou None se a tabela não respondeu."""
        try:
            # ADD soma no próprio banco: dois pods ao mesmo tempo não se atropelam.
            resposta = self._tabela.update_item(
                Key={"PK": "GASTO", "SK": "OPENAI"},
                UpdateExpression="ADD usd :valor",
                ExpressionAttributeValues={":valor": valor},
                ReturnValues="UPDATED_NEW",
            )
            return resposta["Attributes"]["usd"]
        except (BotoCoreError, ClientError):
            log.exception("Gasto de US$ %s não somado na tabela", valor)
            return None

    def guardar(self, alerta, analise, fatos, texto, agora, duracao_s, investigacao=None, modelo=None):
        try:
            # Uma a uma: a role não tem BatchWriteItem.
            for linha in _linhas(alerta, analise, fatos, texto, agora, duracao_s, investigacao, modelo):
                self._tabela.put_item(Item=_para_a_tabela(linha))
        except Exception:
            # Já está no Slack: um erro que saísse daqui devolveria o alerta à fila e repetiria a análise.
            log.exception("Análise enviada ao Slack, mas não gravada na tabela")


def _para_a_tabela(linha):
    # O JSON vem por último: trocar depois dele leva o "n" de um "\n@@", e o texto não abre mais (desafio 0054).
    return {c: json.dumps(v, ensure_ascii=False) if c in EM_JSON else v for c, v in sem_email(linha).items()}


def _linhas(alerta, analise, fatos, texto, agora, duracao_s, investigacao, modelo):
    segundos = int(agora.timestamp())
    inicio = alerta.inicio.astimezone(BRASILIA)
    linhas = [
        {
            "PK": f"ANALISE#{analise}",
            "SK": f"PASSO#{numero:02d}",
            **passo,
            "expira_em": segundos + 30 * DIA,
        }
        for numero, passo in enumerate(fatos["passos"] + (investigacao.passos if investigacao else []), start=1)
    ]
    linhas.append(
        {
            # Agrupada por mês: a role não pode varrer a tabela.
            "PK": f"MES#{inicio:%Y-%m}",
            "SK": f"{inicio.isoformat(timespec='seconds')}#{analise}",
            "analise": analise,
            "alerta": alerta.nome,
            "servico": alerta.servico,
            "severidade": alerta.severidade,
            "duracao_s": duracao_s,
            "mensagem_slack": texto,
            "expira_em": segundos + 365 * DIA,
            **(_da_ia(investigacao, modelo) if investigacao else {}),
        }
    )
    return linhas


def _da_ia(investigacao, modelo):
    return {
        "modelo": modelo.nome,
        "tokens": modelo.tokens,
        "custo_usd": modelo.gasto,
        "consultas": len(investigacao.passos),
        "diagnostico": investigacao.diagnostico,
        "falha": investigacao.falha,
    }
