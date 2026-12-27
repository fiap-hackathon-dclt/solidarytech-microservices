import json
import logging
from datetime import timedelta, timezone

from botocore.exceptions import BotoCoreError, ClientError

log = logging.getLogger(__name__)

BRASILIA = timezone(timedelta(hours=-3))
HORA = 3600
DIA = 24 * HORA

# O último trecho deixa passar a nova tentativa da mesma mensagem; sem ele, o alerta se perderia.
PODE_RESERVAR = "attribute_not_exists(PK) OR reservado_em < :uma_hora_atras OR mensagem = :esta"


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

    def guardar(self, alerta, analise, fatos, texto, agora, duracao_s):
        segundos = int(agora.timestamp())
        inicio = alerta.inicio.astimezone(BRASILIA)
        linhas = [
            {
                "PK": f"ANALISE#{analise}",
                "SK": f"PASSO#{numero:02d}",
                **passo,
                "resposta": json.dumps(passo["resposta"], ensure_ascii=False),
                "expira_em": segundos + 30 * DIA,
            }
            for numero, passo in enumerate(fatos["passos"], start=1)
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
            }
        )
        try:
            # Uma a uma: a role não tem BatchWriteItem.
            for linha in linhas:
                self._tabela.put_item(Item=linha)
        except (BotoCoreError, ClientError):
            log.exception("Análise enviada ao Slack, mas não gravada na tabela")
