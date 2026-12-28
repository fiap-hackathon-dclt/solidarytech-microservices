import json
import re
from functools import partial

from botocore.exceptions import BotoCoreError, ClientError

from fontes import TEMPO_LIMITE, FonteFora
from mascara import PESSOA, sem_ip_publico, sem_pessoa, sem_segredo
from prazo import com_prazo

MAX_MUDANCAS = 400
# Quem mexe na conta o dia todo, sem ninguém pedir. Filtrar pelo serviço esconderia a exclusão de uma chave.
ROTINA = re.compile(r"^AWSServiceRole|^aws:|-karpenter-|-node-|-ci-microservices$")
SEM_BANCO = "DBInstanceNotFound"
PESSOAS = {"IAMUser": "um usuário da conta", "Root": "o usuário root da conta"}
DO_CLUSTER = re.compile(r"\beks-solidarytech-")
DO_TERRAFORM = re.compile(r"-iac-apply$")
CODIGO = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-")
# Só o nome interessa: o começo é igual em todos, e um endereço faria a recomendação da IA ser descartada.
COMECO_DO_NOME = re.compile(r"^(?:arn:[^:]*:[^:]*:[^:]*:\d*:|https?://sqs\.[^/]+/\d+/)")

RECURSOS = {
    "banco do donation": ("AWS/RDS", "DBInstanceIdentifier", "rds-solidarytech-donation"),
    "banco do ngo": ("AWS/RDS", "DBInstanceIdentifier", "rds-solidarytech-ngo"),
    "fila de doações": ("AWS/SQS", "QueueName", "solidarytech-donations"),
    "fila de falhas": ("AWS/SQS", "QueueName", "solidarytech-donations-dlq"),
}
BANCOS = [recurso for recurso, (espaco, _, _) in RECURSOS.items() if espaco == "AWS/RDS"]
MEDIDAS = {
    "AWS/RDS": {
        "cpu_pct": ("CPUUtilization", "Average", 1),
        "conexoes": ("DatabaseConnections", "Maximum", 1),
        "disco_livre_gb": ("FreeStorageSpace", "Minimum", 10**9),
        "memoria_livre_mb": ("FreeableMemory", "Minimum", 10**6),
    },
    "AWS/SQS": {
        "esperando": ("ApproximateNumberOfMessagesVisible", "Maximum", 1),
        "mais_antiga_min": ("ApproximateAgeOfOldestMessage", "Maximum", 60),
    },
}


class Aws:
    def __init__(self, cloudtrail, cloudwatch, rds):
        self._cloudtrail = cloudtrail
        self._cloudwatch = cloudwatch
        self._rds = rds

    def mudancas(self, desde):
        """As mudanças, da mais antiga à mais nova, e o que faltou ler."""
        lidos, motivo = [], ""
        try:
            self._pedir(partial(self._ler, lidos, "ReadOnly", "false", StartTime=desde))
        except FonteFora as erro:
            # Com vários alertas juntos, o CloudTrail recusa no meio: o que já veio são as mais novas.
            if not lidos:
                raise
            motivo = f" ({erro})"
        eventos = tuple(lidos)
        faltou = f"só as {len(eventos)} mais novas{motivo}" if motivo or len(eventos) >= MAX_MUDANCAS else ""
        return [m for m in map(_mudanca, reversed(eventos)) if m], faltou

    def mudanca(self, id):
        eventos = []
        self._pedir(partial(self._ler, eventos, "EventId", id))
        mudanca = _mudanca(eventos[0]) if eventos else None
        if not mudanca:
            raise FonteFora("não achei esta mudança")
        pedido = json.loads(eventos[0]["CloudTrailEvent"]).get("requestParameters")
        # Duas vezes: a política vem como texto dentro do pedido, e nele as aspas mudam.
        texto = sem_segredo(json.dumps(sem_segredo(sem_pessoa(pedido)), ensure_ascii=False, indent=1))
        return {**mudanca, "pedido": sem_ip_publico(texto)}

    def estado_do_banco(self, recurso):
        # Um por um, e não a lista: a permissão só alcança os nossos dois.
        try:
            achados = self._pedir(self._rds.describe_db_instances, DBInstanceIdentifier=RECURSOS[recurso][2])
        except FonteFora as erro:
            if str(erro) == SEM_BANCO:
                return "não existe"
            raise
        return achados["DBInstances"][0]["DBInstanceStatus"]

    def medidas(self, recursos, desde, ate, periodo_s):
        consultas, donos = [], {}
        for recurso in recursos:
            espaco, dimensao, nome = RECURSOS[recurso]
            for medida, (metrica, conta, divisor) in MEDIDAS[espaco].items():
                id = f"m{len(consultas)}"
                donos[id] = (recurso, medida, divisor)
                alvo = {"Namespace": espaco, "MetricName": metrica, "Dimensions": [{"Name": dimensao, "Value": nome}]}
                consultas.append({"Id": id, "MetricStat": {"Metric": alvo, "Period": periodo_s, "Stat": conta}})
        resposta = self._pedir(
            self._cloudwatch.get_metric_data,
            MetricDataQueries=consultas,
            StartTime=desde,
            EndTime=ate,
            ScanBy="TimestampAscending",
        )
        # Medida que não veio também aparece, vazia: a falta dela é um fato.
        series = {recurso: {medida: [] for medida in MEDIDAS[RECURSOS[recurso][0]]} for recurso in recursos}
        for resultado in resposta["MetricDataResults"]:
            recurso, medida, divisor = donos[resultado["Id"]]
            pontos = zip(resultado["Timestamps"], resultado["Values"], strict=True)
            series[recurso][medida] = [(quando, round(valor / divisor, 1)) for quando, valor in pontos]
        return series

    def _ler(self, eventos, campo, valor, **periodo):
        paginas = self._cloudtrail.get_paginator("lookup_events").paginate(
            LookupAttributes=[{"AttributeKey": campo, "AttributeValue": valor}],
            PaginationConfig={"MaxItems": MAX_MUDANCAS, "PageSize": 50},
            **periodo,
        )
        for pagina in paginas:
            eventos += pagina["Events"]

    def _pedir(self, fazer, **parametros):
        try:
            return com_prazo(TEMPO_LIMITE, partial(fazer, **parametros))
        except TimeoutError as erro:
            raise FonteFora(f"não respondeu em {TEMPO_LIMITE} s") from erro
        except ClientError as erro:
            # Só o código: a mensagem traz o número da conta e a role.
            raise FonteFora(erro.response["Error"]["Code"]) from erro
        except BotoCoreError as erro:
            raise FonteFora("sem conexão") from erro


# Só os campos listados saem: o registro inteiro traria o IP e a chave de acesso de quem fez.
def _mudanca(evento):
    registro = json.loads(evento["CloudTrailEvent"])
    servico, falha = registro["eventSource"].partition(".")[0], registro.get("errorCode") or ""
    quem = _quem(registro.get("userIdentity") or {})
    # DryRun é um ensaio, e entrar no console não muda nada.
    if not quem or ROTINA.search(quem) or "DryRun" in falha or servico == "signin":
        return None
    return {
        "id": evento["EventId"],
        "quando": registro["eventTime"],
        "servico": servico,
        "acao": registro["eventName"],
        "recurso": sem_ip_publico(", ".join(_nomes(evento.get("Resources", [])))[:200]),
        "quem": quem,
        "falha": falha,
    }


def _quem(autor):
    emissor, tipo = autor.get("sessionContext", {}).get("sessionIssuer", {}), autor.get("type")
    # Só role tem nome aqui: num acesso temporário de um usuário, o emissor é a pessoa.
    if emissor.get("type") == "Role":
        return emissor["userName"]
    if tipo in (None, "AWSService"):
        return ""
    return PESSOAS.get(tipo, f"um acesso do tipo {tipo}")


def _nomes(recursos):
    nomes = []
    for recurso in recursos:
        nome, tipo = COMECO_DO_NOME.sub("", recurso.get("ResourceName", "")), recurso.get("ResourceType")
        if tipo == "AWS::IAM::User" or nome.startswith("user/"):
            nome = PESSOA
        if nome and tipo != "AWS::IAM::AccessKey" and not CODIGO.search(nome) and nome not in nomes:
            nomes.append(nome)
    # O mesmo recurso costuma vir duas vezes, pelo nome e pelo ARN.
    return [n for n in nomes if not any(outro != n and n.endswith(("/" + outro, ":" + outro)) for outro in nomes)]


def de_automacao(quem):
    return bool(DO_CLUSTER.search(quem) or DO_TERRAFORM.search(quem))
