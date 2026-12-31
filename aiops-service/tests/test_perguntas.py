from datetime import timedelta

import pytest

import perguntas
from alerta import traduzir
from conftest import AGORA, INICIO, mensagem, mudanca_aws
from fontes import FonteFora


def fazer(alerta, fontes):
    return perguntas.fazer(alerta, fontes, AGORA)


def ha(minutos):
    return (AGORA - timedelta(minutes=minutos)).isoformat()


def deployment(nome="donation-service", prontos=2, esperados=2, mudou=600):
    return {
        "metadata": {"name": nome},
        "spec": {
            "replicas": esperados,
            "template": {"spec": {"containers": [{"image": f"registro:5000/{nome}:cb0ab431234567"}]}},
        },
        "status": {
            "readyReplicas": prontos,
            "conditions": [{"type": "Progressing", "lastUpdateTime": ha(mudou)}],
        },
    }


def pod(estado=None, fim=None):
    return {
        "metadata": {"name": "donation-1"},
        "status": {"containerStatuses": [{"state": estado or {"running": {}}, "lastState": fim or {}}]},
    }


def test_thanos_vazio_com_trafego_e_zero_por_cento(alerta, fontes):
    fontes.erros = {}

    fatos = fazer(alerta, fontes)

    assert fatos["servicos_agora"]["donation-service"] == {"por_minuto": 95, "erro_pct": 0, "p95_ms": 6}
    assert fatos["nao_vi"] == []


def test_thanos_vazio_sem_trafego_nao_vira_zero_por_cento(alerta, fontes):
    fontes.trafego = {"ngo-service": 0.0}

    fatos = fazer(alerta, fontes)

    assert fatos["servicos_agora"]["donation-service"] is None
    assert fatos["servicos_agora"]["ngo-service"] is None
    assert "erro e demora do donation-service: sem tráfego para medir" in fatos["nao_vi"]


def test_erro_pequeno_nao_some_no_arredondamento(alerta, fontes):
    fontes.trafego["donation-service"] = 5000.0
    fontes.erros = {"donation-service": 2.0}

    assert fazer(alerta, fontes)["servicos_agora"]["donation-service"]["erro_pct"] == 0.04


def test_uma_fonte_fora_nao_derruba_as_outras(alerta, fontes):
    fontes.fora = {"loki": FonteFora("não respondeu em 10 s")}

    fatos = fazer(alerta, fontes)

    assert "Loki: não respondeu em 10 s" in fatos["nao_vi"]
    assert fatos["logs"] is None
    assert fatos["servicos_agora"]["donation-service"]["por_minuto"] == 95


def test_todas_as_fontes_fora_ainda_devolve_o_que_faltou(alerta, fontes):
    fora = FonteFora("sem conexão")
    nomes = ("thanos", "datadog", "loki", "deployments", "pods", "events", "github", "cloudtrail", "rds", "cloudwatch")
    fontes.fora = dict.fromkeys(nomes, fora)

    fatos = fazer(alerta, fontes)

    # Sem a lista de mudanças não há PR a abrir, e o motivo já saiu uma vez.
    com_falha = [p for p in fatos["passos"] if p["pergunta"] != "prs"]
    assert len(fatos["nao_vi"]) == len(com_falha) == 13 and not fontes.abertos
    assert all(p["falha"] == "sem conexão" for p in com_falha)


def test_resposta_inesperada_nao_derruba_a_analise(alerta, fontes):
    fontes.fora = {"pods": KeyError("status")}

    assert "cluster, pods: resposta inesperada" in fazer(alerta, fontes)["nao_vi"]


def test_erros_repetidos_viram_uma_linha_com_a_contagem(alerta, fontes):
    fontes.linhas = [("donation-service", f"pedido {n}: conexão recusada por 10.0.0.{n}:5432") for n in range(41)]
    fontes.linhas.append(("ngo-service", "tempo esgotado"))

    logs = fazer(alerta, fontes)["logs"]

    assert logs["total"] == 42
    assert [(g["servico"], g["vezes"]) for g in logs["grupos"]] == [("donation-service", 41), ("ngo-service", 1)]


def test_o_deploy_aparece_desde_1_h_antes_do_alerta(alerta, fontes):
    # O alerta tem 15 minutos: a janela é a mesma das mudanças, e não a última hora.
    fontes.objetos["deployments"] = [deployment(mudou=70), deployment("ngo-service", mudou=90)]

    deployments = fazer(alerta, fontes)["deployments"]

    assert deployments["donation-service"]["deploy"]["versao"] == "cb0ab43"
    assert deployments["ngo-service"]["deploy"] is None and deployments["ngo-service"]["versao"] == "cb0ab43"
    # A versão que está rodando é aberta, mesmo sem nenhuma mudança na última hora.
    assert fontes.abertos == [("solidarytech-microservices", "cb0ab43")]


def test_a_lista_fica_na_ultima_hora_e_os_prs_olham_a_semana(alerta, fontes):
    def entrou(minutos, versao, titulo="feat: x"):
        return {"repositorio": "solidarytech-gitops", "versao": versao, "quando": ha(minutos), "titulo": titulo}

    fontes.entraram = [entrou(5000, "1111111"), entrou(76, "2222222", "feat(donation): y"), entrou(74, "3333333")]

    fatos = fazer(alerta, fontes)

    # O alerta tem 15 minutos: a lista começa 75 minutos atrás.
    assert [m["versao"] for m in fatos["mudancas"]] == ["3333333"]
    assert [versao for _, versao in fontes.abertos] == ["3333333", "2222222", "1111111"]
    assert [pr["quando"] for pr in fatos["prs"]["abertos"]] == [ha(74), ha(76), ha(5000)]


def test_deployment_sem_nenhum_pod_pronto(alerta, fontes):
    item = deployment()
    del item["status"]["readyReplicas"]
    fontes.objetos["deployments"] = [item]

    assert fazer(alerta, fontes)["deployments"]["donation-service"]["prontos"] == 0


def test_pods_com_problema(alerta, fontes):
    def caiu(minutos):
        return {"terminated": {"reason": "OOMKilled", "finishedAt": ha(minutos)}}

    fontes.objetos["pods"] = [
        pod(),
        pod(estado={"waiting": {"reason": "CrashLoopBackOff"}}),
        pod(fim=caiu(5)),
        pod(fim=caiu(120)),
    ]

    assert [p["problema"] for p in fazer(alerta, fontes)["pods"]] == ["CrashLoopBackOff", "reiniciou (OOMKilled)"]


def test_so_eventos_da_ultima_hora(alerta, fontes):
    def evento(minutos, motivo):
        return {
            "metadata": {"creationTimestamp": ha(300)},
            "lastTimestamp": ha(minutos),
            "involvedObject": {"name": "donation-1"},
            "reason": motivo,
            "message": "a sonda falhou",
            "count": 3,
        }

    fontes.objetos["events"] = [evento(10, "Unhealthy"), evento(90, "BackOff")]

    eventos = fazer(alerta, fontes)["eventos"]

    assert [(e["motivo"], e["vezes"]) for e in eventos] == [("Unhealthy", 3)]


def test_etapas_de_agora_e_de_antes_do_alerta(alerta, fontes):
    fontes.etapas_antes = []

    fatos = fazer(alerta, fontes)

    assert fatos["etapas_agora"] == fontes.etapas_agora
    assert fatos["etapas_antes"] == []
    cinco, uma_hora = timedelta(minutes=5), timedelta(hours=1)
    # O antes conta do alerta: a partir de agora, cairia dentro do incidente.
    assert fontes.periodos == [(AGORA - cinco, AGORA), (INICIO - uma_hora - cinco, INICIO - uma_hora)]


def test_mudancas_da_aws_agrupadas_por_quem_e_servico(alerta, fontes):
    delas = [mudanca_aws(30 - n, id=str(n), servico="ec2", quem="solidarytech-iac-apply") for n in range(9)]
    fontes.aws.entraram = [*delas, mudanca_aws(10, id="mao"), mudanca_aws(5, id="falhou", falha="AccessDenied")]

    fatos = fazer(alerta, fontes)

    grupos = fatos["mudancas_aws"]["grupos"]
    assert [(g["quem"], g["servico"], g["vezes"]) for g in grupos] == [
        ("solidarytech-iac-apply", "ec2", 9),
        ("um usuário da conta", "iam", 1),
        ("um usuário da conta", "iam", 1),
    ]
    assert [m["id"] for m in grupos[0]["ultimas"]] == ["6", "7", "8"] and grupos[0]["acoes"] == {"PutRolePolicy": 9}
    assert [g["falhas"] for g in grupos] == [[], [], ["AccessDenied"]]
    assert (grupos[0]["de"], grupos[0]["ate"]) == (delas[0]["quando"], delas[-1]["quando"])
    assert fatos["nao_vi"] == []


def test_exclusao_a_mao_nao_some_entre_mudancas_pequenas(alerta, fontes):
    depois = [mudanca_aws(20 - n, id=str(n), acao="TagRole") for n in range(18)]
    fontes.aws.entraram = [mudanca_aws(30, id="apagou", acao="DeleteRolePolicy"), *depois]

    (grupo,) = fazer(alerta, fontes)["mudancas_aws"]["grupos"]

    assert grupo["acoes"] == {"DeleteRolePolicy": 1, "TagRole": 18}
    assert len(grupo["ultimas"]) == 19 and grupo["ultimas"][0]["id"] == "apagou"


def test_de_uma_pessoa_vao_ate_vinte(alerta, fontes):
    fontes.aws.entraram = [mudanca_aws(30, id=str(n)) for n in range(25)]

    (grupo,) = fazer(alerta, fontes)["mudancas_aws"]["grupos"]

    assert grupo["vezes"] == 25 and [m["id"] for m in grupo["ultimas"]] == [str(n) for n in range(5, 25)]


def test_corte_das_mudancas_da_aws_aparece(alerta, fontes):
    fontes.aws.faltou = "só as 400 mais novas"

    assert fazer(alerta, fontes)["nao_vi"] == ["AWS, mudanças: só as 400 mais novas"]


def test_um_banco_sem_resposta_nao_esconde_o_outro(alerta, fontes):
    fontes.fora = {"banco do donation": FonteFora("ThrottlingException")}
    fontes.aws.estados["banco do ngo"] = "storage-full"

    fatos = fazer(alerta, fontes)

    assert fatos["bancos"] == {"banco do donation": None, "banco do ngo": "storage-full"}
    assert fatos["nao_vi"] == ["AWS, estado: banco do donation"]


def test_medidas_da_aws_de_agora_e_de_antes(alerta, fontes):
    def ponto(minutos, valor):
        return AGORA - timedelta(minutes=minutos), valor

    # O alerta começou há 15 min: o antes é de 75 min atrás.
    fontes.aws.series = {
        "banco do donation": {"cpu_pct": [ponto(80, 3.0), ponto(40, 50.0), ponto(5, 91.0)], "conexoes": [ponto(40, 4.0)]},
        "fila de doações": {"esperando": []},
    }

    fatos = fazer(alerta, fontes)

    medidas = fatos["medidas_aws"]
    assert medidas["banco do donation"]["cpu_pct"] == {"agora": 91.0, "antes": 3.0, "pior": 91.0}
    # Parou de medir há 40 min: um valor velho não pode parecer o de agora.
    assert medidas["banco do donation"]["conexoes"] == {"agora": None, "antes": None, "pior": None}
    assert medidas["fila de doações"]["esperando"] == {"agora": None, "antes": None, "pior": None}
    assert fatos["nao_vi"] == ["AWS, sem medida agora: banco do donation, fila de doações"]
    (recursos, desde, ate, periodo_s), = fontes.aws.pedidos
    assert len(recursos) == 4 and periodo_s == 300
    assert (desde, ate) == (INICIO - timedelta(minutes=65), AGORA)


@pytest.mark.parametrize(
    ("medida", "valores", "pior"),
    [
        ("cpu_pct", {50: 97.0, 20: 98.0, 10: 60.0, 5: 22.0}, 98.0),
        ("disco_livre_gb", {50: 0.1, 20: 1.5, 10: 9.0, 5: 18.0}, 1.5),
        ("memoria_livre_mb", {15: 40.0, 5: 145.0}, 40.0),
        # O pico foi antes do alerta: não é dele.
        ("conexoes", {50: 99.0, 5: 4.0}, 4.0),
    ],
)
def test_pior_valor_desde_o_alerta(alerta, fontes, medida, valores, pior):
    pontos = [(AGORA - timedelta(minutes=minutos), valor) for minutos, valor in valores.items()]
    fontes.aws.series = {"banco do ngo": {medida: pontos}}

    visto = fazer(alerta, fontes)["medidas_aws"]["banco do ngo"][medida]

    assert (visto["agora"], visto["pior"]) == (pontos[-1][1], pior)


def test_alerta_que_acabou_de_comecar_usa_a_ultima_medida(fontes):
    alerta = traduzir(mensagem(inicio=AGORA.isoformat()).corpo)
    fontes.aws.mudancas = lambda desde: ([], "")
    fontes.mudancas = fontes.terraform = lambda desde: []
    fontes.aws.series = {"banco do ngo": {"cpu_pct": [(AGORA - timedelta(minutes=9), 91.0)]}}

    assert fazer(alerta, fontes)["medidas_aws"]["banco do ngo"]["cpu_pct"]["pior"] == 91.0


def test_sem_a_lista_a_versao_no_ar_ainda_e_aberta(alerta, fontes):
    fontes.objetos["deployments"] = [deployment()]
    fontes.fora = {"github": FonteFora("HTTP 500")}

    fatos = fazer(alerta, fontes)

    assert [pr["versao"] for pr in fatos["prs"]["abertos"]] == ["cb0ab43"]
    # O motivo já saiu na pergunta das mudanças: não se repete.
    assert not [falta for falta in fatos["nao_vi"] if "PR sem abrir" in falta]


def no_rollout(versao, marca, minutos, pronto=True, **rotulos):
    return {
        "metadata": {
            "name": f"donation-service-{marca}-x",
            "labels": {"rollouts-pod-template-hash": marca, **rotulos},
            "creationTimestamp": ha(minutos),
        },
        "spec": {"containers": [{"image": f"registro:5000/donation-service:{versao}234567"}]},
        "status": {"conditions": [{"type": "Ready", "status": str(pronto)}]},
    }


ANTIGOS = [no_rollout("aaaaaaa", "velho", 300), no_rollout("aaaaaaa", "velho", 20, pronto=False)]
NOVOS = [no_rollout("bbbbbbb", "novo", 12), no_rollout("bbbbbbb", "novo", 11)]


def rollout(peso=0, estavel="velho", terminou=None):
    item = deployment(mudou=1)
    item["spec"]["template"]["spec"]["containers"][0]["image"] = "registro:5000/donation-service:bbbbbbb234567"
    pesos = {"canary": {"weight": peso, "podTemplateHash": "novo"}, "stable": {"weight": 100 - peso}}
    item["status"] |= {"stableRS": estavel, "currentPodHash": "novo", "canary": {"weights": pesos}, "readyReplicas": 3}
    item["status"] |= {"phase": "Degraded", "message": "RolloutAborted: k6 falhou"}
    item["status"]["conditions"].append(
        {"type": "Completed", "status": str(terminou is not None), "lastTransitionTime": ha(terminou or 1)}
    )
    return item


ENCERRANDO = no_rollout("bbbbbbb", "novo", 12)
ENCERRANDO["metadata"]["deletionTimestamp"] = ha(0)
NOVA = {"versao": "bbbbbbb", "troca": "Degraded: RolloutAborted: k6 falhou"}


@pytest.mark.parametrize(
    ("item", "pods", "esperado"),
    [
        # Em teste ou barrada: a do Git é a nova, e quem atende é a antiga. Um pod dela caiu, e isso não é deploy.
        (rollout(peso=0), ANTIGOS, {"prontos": 1, "esperados": 2, "versao": "aaaaaaa", "deploy": None, "nova": NOVA}),
        # Virou, quebrou e perdeu os pedidos: ela pode ser a culpada, e não pode sumir.
        (rollout(peso=0), ANTIGOS + NOVOS, {"prontos": 1, "versao": "aaaaaaa", "deploy": None, "nova": NOVA}),
        # Virou, e a antiga ainda está de pé: ela não entra na conta.
        (rollout(peso=100), ANTIGOS + NOVOS, {"prontos": 2, "versao": "bbbbbbb", "deploy": {"quando": ha(12), "versao": "bbbbbbb"}}),
        # A primeira subida do dia.
        (rollout(peso=0, estavel=""), NOVOS, {"prontos": 2, "versao": "bbbbbbb"}),
        (rollout(peso=0), [], {"prontos": 0, "esperados": 2, "versao": "", "deploy": None}),
        # Sem nenhum pod de pé, a versão que deveria atender ainda é conhecida.
        (rollout(estavel="novo", terminou=600), [], {"prontos": 0, "versao": "bbbbbbb", "deploy": None}),
        # Os dois pods foram recriados horas depois da troca, e isso não é deploy.
        (rollout(estavel="novo", terminou=600), NOVOS, {"prontos": 2, "versao": "bbbbbbb", "deploy": None}),
        (rollout(estavel="novo", terminou=2), NOVOS, {"deploy": {"quando": ha(12), "versao": "bbbbbbb"}}),
        (rollout(estavel="novo", terminou=600), [NOVOS[0], ENCERRANDO], {"prontos": 1}),
    ],
)
def test_no_blue_green_so_conta_a_versao_que_atende(alerta, fontes, item, pods, esperado):
    fontes.objetos |= {"deployments": [deployment("ngo-service")], "rollouts": [item], "pods": pods}

    deployments = fazer(alerta, fontes)["deployments"]

    assert deployments["donation-service"].items() >= esperado.items()
    # Quando a do Git é a que atende, não há outra para mostrar.
    assert "nova" not in deployments["donation-service"] or deployments["donation-service"]["versao"] != "bbbbbbb"
    assert deployments["ngo-service"]["versao"] == "cb0ab43"


def test_rollout_recem_criado_nao_pega_os_pods_dos_outros(alerta, fontes):
    item = {k: v for k, v in rollout().items() if k != "status"}
    do_ngo = {"metadata": {"name": "ngo-1"}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    fontes.objetos |= {"rollouts": [item], "pods": [do_ngo]}

    esperado = {"prontos": 0, "esperados": 2, "versao": "bbbbbbb", "deploy": None}
    assert fazer(alerta, fontes)["deployments"]["donation-service"] == esperado


@pytest.mark.parametrize("caiu", ["rollouts", "pods"])
def test_sem_os_rollouts_os_outros_servicos_continuam_visiveis(alerta, fontes, caiu):
    outros = ("ngo-service", "volunteer-service", "analytics-service")
    fontes.objetos |= {"deployments": [deployment(nome, prontos=0) for nome in outros], "rollouts": [rollout()]}
    fontes.fora[caiu] = FonteFora("HTTP 404")

    fatos = fazer(alerta, fontes)

    assert {nome: d["prontos"] for nome, d in fatos["deployments"].items()} == dict.fromkeys(outros, 0)
    assert "cluster, donation-service: HTTP 404" in fatos["nao_vi"]


def test_problema_na_copia_de_teste_nao_e_problema_de_usuario(alerta, fontes):
    caiu = pod(estado={"waiting": {"reason": "CrashLoopBackOff"}})
    copia = {**caiu, "metadata": {"name": "donation-service-teste-1", "labels": {"ambiente": "teste"}}}
    fontes.objetos["pods"] = [caiu, copia]

    assert [p["pod"] for p in fazer(alerta, fontes)["pods"]] == ["donation-1"]
