import json
from datetime import timedelta

import pytest

from aws import RECURSOS
from conftest import AGORA, mudanca_aws
from consultas import FERRAMENTAS, MAX_MOTIVO, MAX_SERIES, Consultas
from fontes import MAX_ETAPAS, FonteFora
from prs import MAX_LETRAS


def fazer(fontes, ferramenta, /, **argumentos):
    return Consultas(fontes, AGORA).fazer(ferramenta, json.dumps(argumentos))


def test_metrica_mostra_rotulos_horario_e_valor(fontes):
    fontes.resultado = [({"__name__": "x", "http_route": "/donations"}, [[1798396965, "0.1064"]])]

    fonte, texto, falha = fazer(fontes, "consultar_metricas", consulta="x", inicio_min=60)

    assert (fonte, falha) == ("Thanos", "")
    assert texto == 'x{http_route="/donations"} 27/12 15h42=0.1064'
    assert fontes.pedidos == [("x", timedelta(hours=1), 300)]


def test_horario_do_cluster_sai_em_brasilia(fontes):
    fontes.objetos["pods"] = [
        {"metadata": {"name": "p"}, "spec": {}, "status": {"startTime": "2026-12-28T01:02:03Z"}},
    ]

    assert '"inicio": "27/12 22h02:03"' in fazer(fontes, "ver_cluster", tipo="pods", nome="")[1]


def test_series_demais_sao_cortadas_com_aviso(fontes):
    fontes.resultado = [({"pod": str(n)}, [[0, "1"]]) for n in range(140)]

    _, texto, _ = fazer(fontes, "consultar_metricas", consulta="x", inicio_min=0)

    assert texto.startswith(f"[cortado: {MAX_SERIES} de 140 séries")
    assert len(texto.splitlines()) == MAX_SERIES + 1


def test_resposta_grande_e_cortada_com_aviso(fontes):
    fontes.resultado = [({"rotulo": "x" * 500}, [[0, "1"]]) for _ in range(20)]

    _, texto, _ = fazer(fontes, "consultar_metricas", consulta="x", inicio_min=0)

    assert len(texto) < MAX_LETRAS + 100
    assert "[cortado:" in texto


def test_metrica_vazia_nao_vira_zero(fontes):
    assert fazer(fontes, "consultar_metricas", consulta="x", inicio_min=0)[1].startswith("Nenhuma série")


def test_erro_do_thanos_volta_para_a_ia_corrigir(fontes):
    fontes.fora["thanos"] = FonteFora("HTTP 400: parse error")

    assert fazer(fontes, "consultar_metricas", consulta="sum(", inicio_min=0) == ("Thanos", "", "HTTP 400: parse error")


def test_logs_filtram_a_palavra_e_agrupam(fontes):
    fontes.linhas = [("ngo-service", f"conexão recusada {n}") for n in range(3)] + [("ngo-service", "outra coisa")]

    _, texto, _ = fazer(fontes, "buscar_logs", servico="ngo-service", inicio_min=30, fim_min=0, contem="RECUSADA", so_erros=True)

    assert texto.splitlines()[0] == "3 de 4 linhas lidas"
    assert "3x" in texto and "outra coisa" not in texto
    assert fontes.pedidos == [("ngo-service", True, timedelta(minutes=30), timedelta(0))]


def test_logs_alcancam_o_comeco_do_incidente(fontes):
    fazer(fontes, "buscar_logs", servico="ngo-service", inicio_min=60, fim_min=45, contem="", so_erros=True)

    assert fontes.pedidos == [("ngo-service", True, timedelta(minutes=60), timedelta(minutes=45))]


@pytest.mark.parametrize(("inicio", "fim"), [(30, 30), (10, 40), (5000, 4000)])
def test_periodo_vazio_volta_explicado(fontes, inicio, fim):
    pedido = {"servico": "ngo-service", "inicio_min": inicio, "fim_min": fim, "contem": "", "so_erros": True}

    _, texto, falha = fazer(fontes, "buscar_logs", **pedido)

    assert texto == "" and "inicio_min precisa ser maior" in falha
    assert fontes.pedidos == []


@pytest.mark.parametrize("servico", ["argocd", 'x"} or {a="b'])
def test_logs_so_dos_nossos_servicos(fontes, servico):
    _, texto, falha = fazer(fontes, "buscar_logs", servico=servico, inicio_min=5, fim_min=0, contem="", so_erros=False)

    assert texto == "" and "não existe" in falha
    assert fontes.pedidos == []


def test_cluster_nao_mostra_variavel_de_ambiente(fontes):
    container = {"image": "r/donation-service:abc", "env": [{"name": "DB_PASSWORD", "value": "s3nha"}]}
    molde = {"template": {"spec": {"containers": [container]}}}
    fontes.objetos["deployments"] = [{"metadata": {"name": "donation-service"}, "spec": molde, "status": {}}]

    _, texto, falha = fazer(fontes, "ver_cluster", tipo="deployments", nome="donation")

    assert falha == "" and "donation-service:abc" in texto
    assert "s3nha" not in texto and "DB_PASSWORD" not in texto


@pytest.mark.parametrize(
    ("nome", "argumentos"),
    [
        ("apagar_pod", "{}"),
        ("ver_cluster", "{}"),
        ("ver_cluster", "não é json"),
        ("ver_cluster", '{"tipo": "secrets", "nome": ""}'),
    ],
)
def test_pedido_fora_da_lista_nao_e_feito(fontes, nome, argumentos):
    _, texto, falha = Consultas(fontes, AGORA).fazer(nome, argumentos)

    assert texto == "" and falha


def test_ferramentas_no_modo_estrito():
    for ferramenta in FERRAMENTAS:
        campos = ferramenta["parameters"]
        assert ferramenta["strict"] and campos["additionalProperties"] is False
        assert campos["required"] == list(campos["properties"])


@pytest.mark.parametrize(
    "metrica", [({"name": "ngo-service"}, {"name": "donation-service"}), ({"__name__": "a"}, {"__name__": "b"})]
)
def test_series_diferentes_nao_saem_iguais(fontes, metrica):
    fontes.resultado = [(m, [[0, "1"]]) for m in metrica]

    linhas = fazer(fontes, "consultar_metricas", consulta="x", inicio_min=0)[1].splitlines()

    assert linhas[0] != linhas[1]


def test_id_do_container_nao_ocupa_espaco(fontes):
    fontes.resultado = [({"__name__": "m", "pod": "p", "id": "/kubepods/1", "name": "0a1b"}, [[0, "1"]])]

    assert fazer(fontes, "consultar_metricas", consulta="x", inicio_min=0)[1].startswith('m{pod="p"} ')


@pytest.mark.parametrize(
    "consulta",
    [
        '{__name__=~".+"}',
        'count({job="apiserver"})',
        'up or {job=~".+"}',
        'topk(5, count by (pod) ({pod!=""}))', '1 == bool {job=~".+"}', 'up atan2 {job=~".+"}',
     'up * on (pod) group_left {job=~".+"}', 'up / on (pod) group_right {job=~".+"}', '{__name__!="up"}',
        '{namespace!="solidarytech"}',
        '{namespace!~"solidarytech"}',
        '{namespace=~"solidarytech|.+"}',
    ],
)
def test_consulta_a_tudo_nao_chega_ao_thanos(fontes, consulta):
    _, texto, falha = fazer(fontes, "consultar_metricas", consulta=consulta, inicio_min=0)

    assert texto == "" and "nome da métrica" in falha
    assert fontes.pedidos == []


@pytest.mark.parametrize(
    "consulta",
    [
        "up",
        "sum(rate(x[5m]))",
        'label_replace(up, "a", "$1", "pod", "(.{3}).*")',
        'm {http_route="/ngos/{id}"}',
        'count by (__name__) ({namespace="solidarytech"})',
        '{__name__=~"solidarytech_.*"}',
        '{__name__="up"}',
        '1 == bool up{job="x"}',
    ],
)
def test_consulta_com_alvo_passa(fontes, consulta):
    assert fazer(fontes, "consultar_metricas", consulta=consulta, inicio_min=0)[2] == ""


def test_data_impossivel_num_log_nao_esconde_a_linha(fontes):
    fontes.linhas = [("donation-service", "data 2026-02-30T10:00:00Z inválida")]

    pedido = {"servico": "donation-service", "inicio_min": 5, "fim_min": 0, "contem": "", "so_erros": True}

    _, texto, falha = fazer(fontes, "buscar_logs", **pedido)

    assert falha == "" and "2026-02-30T10:00:00Z" in texto


def etapa(id, pai, servico, nome, ms, aos=0, falhou=False, motivo=""):
    inicio = AGORA + timedelta(milliseconds=aos)
    campos = {"id": id, "pai": pai, "servico": servico, "etapa": nome, "inicio": inicio, "ms": ms}
    return {**campos, "falhou": falhou, "motivo": motivo}


def buscar_traces(fontes, **mudancas):
    pedido = {"servico": "analytics-service", "inicio_min": 60, "fim_min": 0, "so_erros": False, **mudancas}
    return fazer(fontes, "buscar_traces", **pedido)


def test_trace_mostra_quem_chamou_quem(fontes):
    fontes.achados = {
        "ce8c": [
            etapa("3", "2", "ngo-service", "GET /ngos/<int:ngo_id>", 3.9, aos=215),
            etapa("1", "0", "donation-service", "POST /donations", 2.4),
            etapa("2", "1", "analytics-service", "GET", 186.7, aos=33),
        ]
    }

    fonte, texto, falha = buscar_traces(fontes)

    assert (fonte, falha) == ("Datadog", "")
    assert texto.splitlines()[0].endswith("3 etapas")
    assert texto.splitlines()[1:] == [
        "  donation-service POST /donations: aos 0 ms, durou 2.4 ms",
        "    analytics-service GET: aos 33 ms, durou 186.7 ms",
        "      ngo-service GET /ngos/<int:ngo_id>: aos 215 ms, durou 3.9 ms",
    ]
    assert fontes.pedidos == [("analytics-service", False, timedelta(minutes=60), timedelta(0))]


def test_trace_mostra_o_motivo_da_falha(fontes):
    fontes.achados = {"1439": [etapa("1", "0", "volunteer-service", "Query DynamoDB", 270.7, falhou=True, motivo="400 negado")]}

    assert "durou 270.7 ms FALHOU: 400 negado" in buscar_traces(fontes, so_erros=True)[1]


def test_etapa_sem_a_de_cima_nao_some(fontes):
    fontes.achados = {"t": [etapa("9", "8", "ngo-service", "GET /ngos", 5)]}

    assert "ngo-service GET /ngos" in buscar_traces(fontes)[1]


@pytest.mark.parametrize(
    ("so_erros", "resposta"), [(False, "Nenhum trace no período."), (True, "Nenhum trace com falha no período.")]
)
def test_sem_trace_a_resposta_diz_o_que_foi_buscado(fontes, so_erros, resposta):
    assert buscar_traces(fontes, so_erros=so_erros)[1] == resposta


def test_corte_de_etapas_e_avisado(fontes):
    muitas = [etapa(str(n), "0", "ngo-service", "SELECT", 1) for n in range(MAX_ETAPAS)]
    fontes.achados = {"lento": [], "antigo": muitas}

    texto = buscar_traces(fontes)[1]

    assert texto.startswith("[cortado: só as 200 primeiras etapas")
    assert "trace lento: nenhuma etapa voltou" in texto


def test_sem_corte_nao_ha_aviso(fontes):
    fontes.achados = {"t": [etapa("1", "0", "ngo-service", "GET /ngos", 5)]}

    assert "cortado" not in buscar_traces(fontes)[1]


def test_motivo_gigante_da_falha_e_cortado(fontes):
    fontes.achados = {"t": [etapa("1", "0", "ngo-service", "GET /ngos", 5, falhou=True, motivo="x" * 3000)]}

    assert buscar_traces(fontes)[1].count("x") == MAX_MOTIVO


def test_traces_so_dos_nossos_servicos(fontes):
    _, texto, falha = buscar_traces(fontes, servico="* OR service:x")

    assert texto == "" and "não existe" in falha
    assert fontes.pedidos == []


def ver_mudanca(fontes, **mudancas):
    pedido = {"repositorio": "solidarytech-iac", "versao": "247f0a8", "arquivo": "", **mudancas}
    return fazer(fontes, "ver_mudanca", **pedido)


def test_mudanca_mostra_as_linhas_com_a_documentacao_por_ultimo(fontes):
    fontes.aberta["arquivos"] = [
        {"nome": "README.md", "mais": 1, "menos": 1, "diff": "+doc"},
        {"nome": "infra/iam.tf", "mais": 9, "menos": 2, "diff": "+dynamodb:Query"},
        {"nome": "logo.png", "mais": 0, "menos": 0, "diff": ""},
    ]

    fonte, texto, falha = ver_mudanca(fontes)

    assert (fonte, falha) == ("GitHub", "")
    assert texto == (
        "24/12 19h09:45 Índice (PR #30)\nArquivos: README.md (+1 -1), infra/iam.tf (+9 -2), logo.png (+0 -0)\n"
        "\ninfra/iam.tf\n+dynamodb:Query\n\nlogo.png\nsem linhas para mostrar\n\nREADME.md\n+doc"
    )
    assert fontes.pedidos == [("solidarytech-iac", "247f0a8")]


def test_mudanca_de_um_arquivo_so_ainda_lista_os_outros(fontes):
    fontes.aberta["arquivos"] = [{"nome": n, "mais": 1, "menos": 0, "diff": f"+em {n}"} for n in ("a.tf", "b.tf")]

    texto = ver_mudanca(fontes, arquivo="b.tf")[1]

    assert "a.tf (+1 -0)" in texto and "+em b.tf" in texto and "+em a.tf" not in texto


@pytest.mark.parametrize("versao", ["main", "", "247f0a", "247f0a8/../../x", "247f0a8?a=b", "a" * 41, "247f0a8\n"])
def test_so_codigo_de_commit_entra_no_endereco(fontes, versao):
    _, texto, falha = ver_mudanca(fontes, versao=versao)

    assert texto == "" and "código do commit" in falha
    assert fontes.pedidos == []


def test_mudanca_so_dos_nossos_repositorios(fontes):
    assert "não existe" in ver_mudanca(fontes, repositorio="../outra-org/repo")[2]
    assert fontes.pedidos == []


def test_mudanca_da_aws_mostra_quem_o_que_e_o_pedido(fontes):
    id = mudanca_aws()["id"]
    fontes.aws.aberta["falha"] = "AccessDenied"

    fonte, texto, falha = fazer(fontes, "ver_mudanca_aws", id=id)

    assert (fonte, falha) == ("AWS", "") and fontes.aws.pedidos == [id]
    primeira, recurso, pedido = texto.splitlines()
    assert primeira.endswith("iam PutRolePolicy, por um usuário da conta, FALHOU: AccessDenied") and "Z" not in primeira
    assert recurso == "Recurso: role-eks-volunteer" and "dynamodb:Query" in pedido


@pytest.mark.parametrize("id", ["", "PutRolePolicy", "0a1b2c3d-0000-4000-8000-00000000000a\n", "*"])
def test_so_id_de_mudanca_chega_a_aws(fontes, id):
    _, texto, falha = fazer(fontes, "ver_mudanca_aws", id=id)

    assert texto == "" and "código da mudança" in falha
    assert fontes.aws.pedidos == []


@pytest.mark.parametrize(("inicio", "passo_s"), [(5, 60), (60, 300), (1440, 7200)])
def test_banco_ou_fila_mostra_a_evolucao(fontes, inicio, passo_s):
    fontes.aws.series = {"banco do ngo": {"cpu_pct": [(AGORA, 91.3)], "conexoes": []}}

    fonte, texto, falha = fazer(fontes, "ver_banco_ou_fila", recurso="banco do ngo", inicio_min=inicio, fim_min=0)

    assert (fonte, falha) == ("AWS", "")
    aviso, cpu, conexoes, *_ = texto.splitlines()
    assert aviso.startswith(f"[um ponto a cada {passo_s // 60} min: cpu_pct é a média")
    assert cpu.startswith("cpu_pct: ") and cpu.endswith("=91.3") and conexoes == "conexoes: nenhum dado no período"
    assert fontes.aws.pedidos == [(["banco do ngo"], AGORA - timedelta(minutes=inicio), AGORA, passo_s)]


@pytest.mark.parametrize("mudancas", [{"recurso": "banco da folha"}, {"inicio_min": 10, "fim_min": 40}])
def test_so_os_nossos_bancos_e_filas_num_periodo_valido(fontes, mudancas):
    pedido = {"recurso": "banco do ngo", "inicio_min": 60, "fim_min": 0, **mudancas}

    assert fazer(fontes, "ver_banco_ou_fila", **pedido)[2]
    assert fontes.aws.pedidos == []


def test_toda_ferramenta_oferecida_a_ia_existe(fontes):
    oferecidas = {f["name"] for f in FERRAMENTAS}

    assert oferecidas == set(Consultas(fontes, AGORA)._permitidas)
    assert next(f for f in FERRAMENTAS if f["name"] == "ver_banco_ou_fila")["parameters"]["properties"]["recurso"]["enum"] == [*RECURSOS]


@pytest.mark.parametrize(
    ("estado", "troca"),
    [
        ({"phase": "Degraded", "message": "k6 falhou"}, "a versão do Git recebe 0% dos pedidos. Degraded: k6 falhou"),
        ({"phase": "Paused", "canary": {"weights": {"canary": {"weight": 100}}}}, "a versão do Git recebe 100% dos pedidos. Paused"),
        ({"phase": "Healthy", "stableRS": "novo"}, "a versão do Git recebe 100% dos pedidos. Healthy"),
    ],
    ids=["barrada", "virou", "terminou"],
)
def test_cluster_diz_quanto_vai_para_a_versao_do_git(fontes, estado, troca):
    molde = {"template": {"spec": {"containers": [{"image": "r/donation-service:abc"}]}}}
    estado = {"stableRS": "velho", "currentPodHash": "novo", "readyReplicas": 4, **estado}
    fontes.objetos["deployments"] = [{"metadata": {"name": "ngo-service"}, "spec": molde, "status": {}}]
    fontes.objetos["rollouts"] = [{"metadata": {"name": "donation-service"}, "spec": molde, "status": estado}]

    _, texto, falha = fazer(fontes, "ver_cluster", tipo="deployments", nome="")
    ngo, donation = map(json.loads, texto.splitlines())

    assert falha == "" and "troca" not in ngo and ngo["imagem"] == "donation-service:abc"
    assert donation["troca"] == troca and donation["imagem_do_git"] == "donation-service:abc"
    # Os 4 somam as duas versões: não podem sair como os prontos do serviço.
    assert donation["prontos_das_duas_versoes"] == 4 and not {"imagem", "prontos"} & donation.keys()


def test_cluster_sem_os_rollouts_ainda_mostra_os_outros(fontes):
    molde = {"template": {"spec": {"containers": [{"image": "r/ngo-service:abc"}]}}}
    fontes.objetos["deployments"] = [{"metadata": {"name": "ngo-service"}, "spec": molde, "status": {}}]
    fontes.fora["rollouts"] = FonteFora("HTTP 404")

    _, texto, falha = fazer(fontes, "ver_cluster", tipo="deployments", nome="")

    assert falha == "" and '"nome": "ngo-service"' in texto
    assert texto.startswith("[não consegui ver os serviços em blue/green: HTTP 404]")
