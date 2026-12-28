import json
import threading
import time
from datetime import timedelta
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from botocore.stub import ANY, Stubber

import aws as modulo
from aws import MAX_MUDANCAS, Aws, de_automacao
from conftest import AGORA
from fontes import FonteFora

DESDE = AGORA - timedelta(hours=1)
ID = "0a1b2c3d-0000-4000-8000-00000000000a"
CONTA = "123456789012"


def role(nome):
    return {"type": "AssumedRole", "sessionContext": {"sessionIssuer": {"type": "Role", "userName": nome}}}


def evento(acao="PutRolePolicy", servico="iam", autor=None, recursos=(), **registro):
    completo = {
        "eventTime": "2026-12-24T22:19:04Z",
        "eventSource": f"{servico}.amazonaws.com",
        "eventName": acao,
        "userIdentity": autor or role("solidarytech-iac-apply"),
        "sourceIPAddress": "200.150.10.20",
        **registro,
    }
    nomes = [{"ResourceName": nome} | ({"ResourceType": tipo} if tipo else {}) for nome, tipo in recursos]
    return {"EventId": ID, "Resources": nomes, "CloudTrailEvent": json.dumps(completo)}


@pytest.fixture
def cliente():
    """Um cliente de verdade, com respostas falsas: o boto confere o nome e o tipo de cada parâmetro."""
    feitos = []

    def abrir(nome, *respostas):
        real = boto3.client(nome, region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
        falso = Stubber(real)
        for operacao, resposta, esperado in respostas:
            if isinstance(resposta, str):
                falso.add_client_error(operacao, resposta, f"arn:aws:iam::{CONTA}:role/x is not authorized")
            else:
                falso.add_response(operacao, resposta, esperado)
        falso.activate()
        feitos.append(falso)
        return real

    yield abrir
    for falso in feitos:
        falso.assert_no_pending_responses()


def trilha(cliente, *eventos):
    esperado = {
        "LookupAttributes": [{"AttributeKey": "ReadOnly", "AttributeValue": "false"}],
        "StartTime": DESDE,
        "MaxResults": 50,
    }
    return Aws(cliente("cloudtrail", ("lookup_events", {"Events": list(eventos)}, esperado)), None, None)


def test_mudancas_da_mais_antiga_a_mais_nova(cliente):
    nova = evento(recursos=[("role-eks-volunteer", "AWS::IAM::Role")])
    antiga = evento("UpdateTable", "dynamodb", eventTime="2026-12-24T22:10:26Z", errorCode="ValidationException")

    achadas, faltou = trilha(cliente, nova, antiga).mudancas(DESDE)

    assert [m["acao"] for m in achadas] == ["UpdateTable", "PutRolePolicy"] and faltou == ""
    assert achadas[0]["falha"] == "ValidationException"
    assert achadas[1] == {
        "id": ID,
        "quando": "2026-12-24T22:19:04Z",
        "servico": "iam",
        "acao": "PutRolePolicy",
        "recurso": "role-eks-volunteer",
        "quem": "solidarytech-iac-apply",
        "falha": "",
    }


@pytest.mark.parametrize(
    "rotina",
    [
        {"autor": role("AWSServiceRoleForAutoScaling")},
        {"autor": role("role-eks-solidarytech-karpenter-controller")},
        {"autor": role("role-eks-solidarytech-node-group")},
        {"autor": role("solidarytech-ci-microservices")},
        {"autor": {"type": "AWSService", "invokedBy": "rds.amazonaws.com"}},
        {"errorCode": "Client.DryRunOperation"},
        {"userIdentity": None},
        {"autor": {"invokedBy": "AWS Internal"}},
        {"acao": "ConsoleLogin", "servico": "signin", "autor": {"type": "IAMUser"}},
    ],
)
def test_rotina_da_conta_fica_de_fora(cliente, rotina):
    assert trilha(cliente, evento(**rotina)).mudancas(DESDE) == ([], "")


@pytest.mark.parametrize(("tipo", "quem"), [("IAMUser", "um usuário da conta"), ("Root", "o usuário root da conta")])
def test_pessoa_aparece_sem_o_nome(cliente, tipo, quem):
    # Num acesso temporário, o nome da pessoa vem no emissor.
    emissor = {"type": "IAMUser", "userName": "nome.da.pessoa"}
    autor = {
        "type": tipo,
        "userName": "nome.da.pessoa",
        "accessKeyId": "AKIAIOSFODNN7EXAMPLE",
        "sessionContext": {"sessionIssuer": emissor},
    }

    achadas, _ = trilha(cliente, evento("DeleteQueue", "sqs", autor)).mudancas(DESDE)

    assert achadas[0]["quem"] == quem and "nome.da.pessoa" not in str(achadas)


@pytest.mark.parametrize(
    ("recursos", "nome"),
    [
        # O CloudTrail dá à fila o endereço inteiro, com o número da conta.
        ([(f"https://sqs.us-east-1.amazonaws.com/{CONTA}/solidarytech-donations", "AWS::SQS::Queue")], "solidarytech-donations"),
        ([(f"arn:aws:iam::{CONTA}:role/x", "AWS::IAM::Role"), ("x", "AWS::IAM::Role")], "x"),
        ([(f"arn:aws:secretsmanager:us-east-1:{CONTA}:secret:solidarytech/db-Ab1", None)], "secret:solidarytech/db-Ab1"),
        ([("AKIAIOSFODNN7EXAMPLE", "AWS::IAM::AccessKey"), ("nome.da.pessoa", "AWS::IAM::User")], "[usuário]"),
        ([(f"arn:aws:iam::{CONTA}:user/nome.da.pessoa", None)], "[usuário]"),
        ([(ID, "AWS::KMS::Key"), (f"arn:aws:kms:us-east-1:{CONTA}:key/{ID}", "AWS::KMS::Key")], ""),
        ([("regra-200.150.10.20", "AWS::EC2::SecurityGroupRule"), ("sg-1", None), ("sg-1", None)], "regra-[ip], sg-1"),
        ([("f" * 300, None)], "f" * 200),
    ],
)
def test_nome_do_recurso_curto_e_sem_dado_pessoal(cliente, recursos, nome):
    achadas, _ = trilha(cliente, evento(recursos=recursos)).mudancas(DESDE)

    assert achadas[0]["recurso"] == nome


def test_recurso_sem_nome_nao_derruba_a_leitura(cliente):
    sem_nome = evento() | {"Resources": [{"ResourceType": "AWS::IAM::Role"}]}

    assert trilha(cliente, sem_nome).mudancas(DESDE)[0][0]["recurso"] == ""


def paginas(quantas):
    esperado = dict.fromkeys(("LookupAttributes", "StartTime", "MaxResults"), ANY)
    return [
        ("lookup_events", {"Events": [evento()] * 50, "NextToken": str(n)}, esperado | ({"NextToken": ANY} if n else {}))
        for n in range(quantas)
    ]


def test_corte_das_mudancas_e_avisado(cliente):
    achadas, faltou = Aws(cliente("cloudtrail", *paginas(MAX_MUDANCAS // 50)), None, None).mudancas(DESDE)

    assert len(achadas) == MAX_MUDANCAS and faltou == "só as 400 mais novas"


def test_recusa_no_meio_guarda_o_que_ja_leu(cliente):
    trilha = cliente("cloudtrail", *paginas(2), ("lookup_events", "ThrottlingException", None))

    achadas, faltou = Aws(trilha, None, None).mudancas(DESDE)

    assert len(achadas) == 100 and faltou == "só as 100 mais novas (ThrottlingException)"


def test_recusa_na_primeira_pagina_e_uma_falha(cliente):
    with pytest.raises(FonteFora, match="ThrottlingException"):
        Aws(cliente("cloudtrail", ("lookup_events", "ThrottlingException", None)), None, None).mudancas(DESDE)


@pytest.mark.parametrize(
    ("quem", "automacao"),
    [
        ("solidarytech-iac-apply", True),
        ("role-eks-solidarytech-aws-lb-controller", True),
        ("eks-solidarytech-ebs-csi-c9f7fb64b1504cade9a6897268", True),
        ("um usuário da conta", False),
        ("o usuário root da conta", False),
        ("AWSReservedSSO_Admin_0123456789abcdef", False),
    ],
)
def test_so_o_cluster_e_o_terraform_sao_automacao(quem, automacao):
    assert de_automacao(quem) is automacao


def test_acesso_de_tipo_desconhecido_aparece(cliente):
    achadas, _ = trilha(cliente, evento("DeleteQueue", "sqs", {"type": "AWSAccount"})).mudancas(DESDE)

    assert achadas[0]["quem"] == "um acesso do tipo AWSAccount"


def abrir(cliente, pedido):
    esperado = {"LookupAttributes": [{"AttributeKey": "EventId", "AttributeValue": ID}], "MaxResults": 50}
    resposta = {"Events": [evento(requestParameters=pedido)]}
    return Aws(cliente("cloudtrail", ("lookup_events", resposta, esperado)), None, None).mudanca(ID)


def test_mudanca_aberta_mostra_o_pedido_sem_segredo_nem_ip_publico(cliente):
    politica = json.dumps({"Statement": [{"Action": "dynamodb:Query", "password": "S3nha!forte"}]})
    pedido = {"policyDocument": politica, "cidrs": ["200.150.10.20/32", "10.10.0.0/16"], "masterUserPassword": "S3nha!forte", "userName": "nome.da.pessoa"}

    texto = abrir(cliente, pedido)["pedido"]

    assert "dynamodb:Query" in texto and "10.10.0.0/16" in texto and "[ip]/32" in texto and "[usuário]" in texto
    assert "S3nha" not in texto and "200.150" not in texto and "nome.da.pessoa" not in texto


@pytest.mark.parametrize("eventos", [[], [evento(autor=role("AWSServiceRoleForAutoScaling"))]])
def test_id_que_nao_e_de_uma_mudanca_nao_abre(cliente, eventos):
    aws = Aws(cliente("cloudtrail", ("lookup_events", {"Events": eventos}, None)), None, None)

    with pytest.raises(FonteFora, match="não achei"):
        aws.mudanca(ID)


def test_estado_dos_dois_bancos(cliente):
    def banco(nome, estado):
        return "describe_db_instances", {"DBInstances": [{"DBInstanceStatus": estado}]}, {"DBInstanceIdentifier": nome}

    aws = Aws(None, None, cliente("rds", banco("rds-solidarytech-donation", "stopped"), banco("rds-solidarytech-ngo", "available")))

    assert aws.estado_do_banco("banco do donation") == "stopped" and aws.estado_do_banco("banco do ngo") == "available"


def test_banco_apagado_nao_e_uma_falha_de_leitura(cliente):
    rds = cliente("rds", ("describe_db_instances", "DBInstanceNotFound", None))

    assert Aws(None, None, rds).estado_do_banco("banco do ngo") == "não existe"


def test_medidas_na_unidade_de_quem_le(cliente):
    def resultado(id, *valores):
        return {"Id": id, "Timestamps": [DESDE] * len(valores), "Values": valores}

    respondido = {"MetricDataResults": [resultado("m0", 3.24), resultado("m1", 2.0), resultado("m2", 18.4e9), resultado("m3"), resultado("m4", 7.0), resultado("m5", 95.0)]}
    esperado = {"MetricDataQueries": ANY, "StartTime": DESDE, "EndTime": AGORA, "ScanBy": "TimestampAscending"}
    cloudwatch = cliente("cloudwatch", ("get_metric_data", respondido, esperado))

    medidas = Aws(None, cloudwatch, None).medidas(["banco do ngo", "fila de doações"], DESDE, AGORA, 300)

    assert medidas == {
        "banco do ngo": {
            "cpu_pct": [(DESDE, 3.2)],
            "conexoes": [(DESDE, 2.0)],
            "disco_livre_gb": [(DESDE, 18.4)],
            "memoria_livre_mb": [],
        },
        "fila de doações": {"esperando": [(DESDE, 7.0)], "mais_antiga_min": [(DESDE, 1.6)]},
    }


def test_medida_que_a_aws_nao_devolveu_aparece_vazia():
    cloudwatch = MagicMock()
    cloudwatch.get_metric_data.return_value = {"MetricDataResults": []}

    assert Aws(None, cloudwatch, None).medidas(["fila de falhas"], DESDE, AGORA, 60) == {
        "fila de falhas": {"esperando": [], "mais_antiga_min": []}
    }


def test_cada_medida_pede_o_recurso_certo():
    cloudwatch = MagicMock()
    cloudwatch.get_metric_data.return_value = {"MetricDataResults": []}

    Aws(None, cloudwatch, None).medidas(["banco do donation", "fila de falhas"], DESDE, AGORA, 60)

    pedidas = [c["MetricStat"] for c in cloudwatch.get_metric_data.call_args.kwargs["MetricDataQueries"]]
    assert {p["Period"] for p in pedidas} == {60}
    assert [(p["Metric"]["MetricName"], p["Metric"]["Dimensions"][0]["Value"], p["Stat"]) for p in pedidas] == [
        ("CPUUtilization", "rds-solidarytech-donation", "Average"),
        ("DatabaseConnections", "rds-solidarytech-donation", "Maximum"),
        ("FreeStorageSpace", "rds-solidarytech-donation", "Minimum"),
        ("FreeableMemory", "rds-solidarytech-donation", "Minimum"),
        ("ApproximateNumberOfMessagesVisible", "solidarytech-donations-dlq", "Maximum"),
        ("ApproximateAgeOfOldestMessage", "solidarytech-donations-dlq", "Maximum"),
    ]


def test_sem_permissao_so_o_codigo_aparece(cliente):
    aws = Aws(None, None, cliente("rds", ("describe_db_instances", "AccessDenied", None)))

    with pytest.raises(FonteFora) as erro:
        aws.estado_do_banco("banco do ngo")

    assert str(erro.value) == "AccessDenied"


def test_sem_conexao_vira_um_motivo_legivel():
    rds = MagicMock()
    rds.describe_db_instances.side_effect = EndpointConnectionError(endpoint_url="https://rds")

    with pytest.raises(FonteFora, match="^sem conexão$"):
        Aws(None, None, rds).estado_do_banco("banco do ngo")


def test_aws_lenta_nao_segura_a_analise(monkeypatch):
    monkeypatch.setattr(modulo, "TEMPO_LIMITE", 0.05)
    solta, rds = threading.Event(), MagicMock()
    rds.describe_db_instances.side_effect = lambda **_: solta.wait(5)
    comeco = time.monotonic()

    with pytest.raises(FonteFora, match="não respondeu"):
        Aws(None, None, rds).estado_do_banco("banco do ngo")

    solta.set()
    assert time.monotonic() - comeco < 1
