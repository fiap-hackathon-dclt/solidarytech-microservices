import logging
import os
import sys
import time
from datetime import UTC, datetime
from functools import partial

import boto3

import perguntas
import slack
from alerta import traduzir
from fila import Fila
from fontes import Fontes
from memoria import Memoria

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger(__name__)

OBRIGATORIAS = ("AWS_SQS_URL", "AWS_DYNAMODB_TABLE", "SLACK_WEBHOOK_URL", "THANOS_URL", "LOKI_URL")


def processar(fila, memoria, fontes, enviar):
    mensagem = fila.receber()
    if mensagem is None:
        log.info("Fila vazia")
        return
    agora, comeco = datetime.now(UTC), time.monotonic()
    alerta = traduzir(mensagem.corpo)
    if not alerta.disparado:
        log.info("%s: volta ao normal, nada a analisar", alerta.nome)
        fila.apagar(mensagem)
        return
    if not memoria.reservar(alerta, mensagem.id, agora):
        log.info("%s: já analisado há menos de 1 h", alerta.nome)
        fila.apagar(mensagem)
        return
    fatos = perguntas.fazer(alerta, fontes, agora)
    texto = slack.montar(alerta, fatos, agora)
    enviar(texto)
    memoria.guardar(alerta, mensagem.id, fatos, texto, agora, round(time.monotonic() - comeco))
    # Só no fim: se algo falhar antes, a mensagem volta para a fila.
    fila.apagar(mensagem)
    log.info("%s: fatos enviados", alerta.nome)


def main():
    faltando = [nome for nome in OBRIGATORIAS if not os.getenv(nome)]
    if faltando:
        log.critical("Variáveis não definidas: %s", ", ".join(faltando))
        sys.exit(1)
    regiao = os.getenv("AWS_REGION", "us-east-1")
    processar(
        Fila(boto3.client("sqs", region_name=regiao), os.environ["AWS_SQS_URL"]),
        Memoria(boto3.resource("dynamodb", region_name=regiao).Table(os.environ["AWS_DYNAMODB_TABLE"])),
        Fontes(
            os.environ["THANOS_URL"],
            os.environ["LOKI_URL"],
            os.getenv("KUBERNETES_URL", "https://kubernetes.default.svc"),
        ),
        partial(slack.enviar, os.environ["SLACK_WEBHOOK_URL"]),
    )


if __name__ == "__main__":
    main()
