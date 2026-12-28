import json
import logging
import os
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import partial

import boto3
from botocore.config import Config

import perguntas
import slack
from alerta import traduzir
from aws import Aws
from consultas import Consultas
from emails import sem_email
from fila import Fila
from fontes import Fontes
from investigacao import investigar
from memoria import Memoria
from modelo import Modelo, SemModelo

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger(__name__)

OBRIGATORIAS = ("AWS_SQS_URL", "AWS_DYNAMODB_TABLE", "SLACK_WEBHOOK_URL", "THANOS_URL", "LOKI_URL")
# No padrão do boto, uma tabela muda seguraria cada chamada por 4 min, e o Job acabaria antes do aviso.
TABELA = Config(connect_timeout=5, read_timeout=5, retries={"total_max_attempts": 2})
# O CloudTrail aceita 2 pedidos por segundo na conta inteira, e vários alertas chegam juntos. Quem limita o total é o prazo.
TRILHA = TABELA.merge(Config(retries={"total_max_attempts": 8, "mode": "standard"}))
# US$ por milhão de tokens: trocar de modelo é trocar o nome e os preços.
PRECOS = '{"entrada":0.10,"cache":0.01,"gravacao":0.125,"saida":0.50}'


def _numero(nome, padrao):
    # O pod só nasce com um alerta: parar por um valor errado seria perder o aviso.
    try:
        return Decimal(os.getenv(nome, padrao))
    except InvalidOperation:
        log.error("%s não é um número: vale o padrão, %s", nome, padrao)
        return Decimal(padrao)


MAX_CONSULTAS = int(_numero("IA_MAX_CONSULTAS", "15"))
TEMPO_LIMITE_S = int(_numero("IA_TEMPO_LIMITE_S", "300"))
AVISO_USD = _numero("IA_AVISO_USD", "4")


def processar(fila, memoria, fontes, enviar, modelo):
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
    investigacao = investigar(alerta, fatos, Consultas(fontes, agora), modelo, comeco + TEMPO_LIMITE_S, MAX_CONSULTAS)
    aviso = _avisar_gasto(memoria.somar_gasto(modelo.gasto))
    texto = sem_email(slack.montar(alerta, fatos, agora, investigacao, aviso))
    enviar(texto)
    duracao_s = round(time.monotonic() - comeco)
    memoria.guardar(alerta, mensagem.id, fatos, texto, agora, duracao_s, investigacao, modelo)
    # Só no fim: se algo falhar antes, a mensagem volta para a fila.
    fila.apagar(mensagem)
    log.info("%s: %s enviado", alerta.nome, "diagnóstico" if investigacao.diagnostico else "fatos")


def _avisar_gasto(total):
    if total is None or total < AVISO_USD:
        return ""
    gasto = f"{total:.2f}".replace(".", ",")
    return f"A IA já gastou US$ {gasto}. O aviso começa em US$ {AVISO_USD}."


def _modelo():
    chave = os.getenv("OPENAI_API_KEY")
    if not chave:
        return SemModelo("a chave da OpenAI não está cadastrada")
    try:
        lidos = json.loads(os.getenv("OPENAI_PRECOS", PRECOS))
        precos = {tipo: Decimal(str(lidos[tipo])) for tipo in json.loads(PRECOS)}
    except (ValueError, KeyError, TypeError, InvalidOperation):
        # Sem preço não há como saber o gasto.
        return SemModelo("a variável OPENAI_PRECOS está errada")
    return Modelo(
        os.getenv("OPENAI_URL", "https://api.openai.com/v1"),
        chave,
        os.getenv("OPENAI_MODEL", "gpt-6-luna"),
        precos,
        os.getenv("OPENAI_ESFORCO", "medium"),
    )


def main():
    faltando = [nome for nome in OBRIGATORIAS if not os.getenv(nome)]
    if faltando:
        log.critical("Variáveis não definidas: %s", ", ".join(faltando))
        sys.exit(1)
    regiao = os.getenv("AWS_REGION", "us-east-1")
    processar(
        Fila(boto3.client("sqs", region_name=regiao), os.environ["AWS_SQS_URL"]),
        Memoria(boto3.resource("dynamodb", region_name=regiao, config=TABELA).Table(os.environ["AWS_DYNAMODB_TABLE"])),
        Fontes(
            os.environ["THANOS_URL"],
            os.environ["LOKI_URL"],
            os.getenv("KUBERNETES_URL", "https://kubernetes.default.svc"),
            f"https://api.{os.getenv('DD_SITE', 'datadoghq.com')}",
            # Sem elas o Datadog responde 401, e a análise segue com isso em "não consegui ver".
            {"DD-API-KEY": os.getenv("DD_API_KEY", ""), "DD-APPLICATION-KEY": os.getenv("DD_APP_KEY", "")},
            os.getenv("GITHUB_URL", "https://api.github.com/repos/fiap-hackathon-dclt"),
            Aws(
                boto3.client("cloudtrail", region_name=regiao, config=TRILHA),
                boto3.client("cloudwatch", region_name=regiao, config=TABELA),
                boto3.client("rds", region_name=regiao, config=TABELA),
            ),
        ),
        partial(slack.enviar, os.environ["SLACK_WEBHOOK_URL"]),
        _modelo(),
    )


if __name__ == "__main__":
    main()
