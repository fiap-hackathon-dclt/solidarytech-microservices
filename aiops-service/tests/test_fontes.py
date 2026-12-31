import io
import json
import threading
import time
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import unquote

import pytest

import fontes as modulo
from conftest import AGORA
from fontes import FonteFora, Fontes

CHAVES = {"DD-API-KEY": "da-conta", "DD-APPLICATION-KEY": "dos-traces"}
DESDE = AGORA - timedelta(minutes=5)


@pytest.fixture
def responder(monkeypatch):
    def configurar(resposta):
        def urlopen(pedido, timeout, context=None):
            assert timeout == 10
            if isinstance(resposta, Exception):
                raise resposta
            return nullcontext(io.StringIO(resposta if isinstance(resposta, str) else json.dumps(resposta)))

        monkeypatch.setattr(modulo, "urlopen", urlopen)
        return Fontes("http://thanos", "http://loki", "http://cluster", "http://datadog", CHAVES, "http://github")

    return configurar


@pytest.mark.parametrize(
    ("erro", "motivo"),
    [
        (HTTPError("http://thanos", 503, "", {}, None), "HTTP 503"),
        (TimeoutError(), "não respondeu em 10 s"),
        (URLError(TimeoutError()), "não respondeu em 10 s"),
        (URLError(ConnectionRefusedError()), "sem conexão"),
        ("<html>", "resposta inválida"),
    ],
)
def test_falha_vira_um_motivo_legivel(responder, erro, motivo):
    with pytest.raises(FonteFora, match=motivo):
        responder(erro).metricas("up", AGORA)


def test_metricas_por_servico_sem_os_valores_que_nao_sao_numero(responder):
    series = [
        {"metric": {"exported_job": "solidarytech/ngo-service"}, "value": [0, "196"]},
        {"metric": {"exported_job": "solidarytech/donation-service"}, "value": [0, "NaN"]},
    ]

    assert responder({"data": {"result": series}}).metricas("up", AGORA) == {"ngo-service": 196.0}


def test_log_traz_a_linha_e_a_excecao(responder):
    grupo = {
        "stream": {"service_name": "analytics-service", "exception_message": "acesso negado"},
        "values": [["1000000000", "erro ao ler os totais"]],
    }

    linhas = responder({"data": {"result": [grupo]}}).logs(AGORA, AGORA)

    assert linhas == [("analytics-service", "erro ao ler os totais: acesso negado", datetime.fromtimestamp(1, UTC))]


def test_resposta_gigante_nao_enche_a_memoria(responder):
    with pytest.raises(FonteFora, match="10 MB"):
        responder("[" + " " * modulo.MAX_BYTES + "]").metricas("up", AGORA)


VAZOU = "login recusado, password=Inventada123"
UM_LOG = {"data": {"result": [{"stream": {"exception_message": VAZOU}, "values": [["0", VAZOU]]}]}}


@pytest.mark.parametrize(
    ("resposta", "consultar"),
    [
        (UM_LOG, lambda f: f.logs(AGORA, AGORA)),
        ({"data": {"result": [{"metric": {"erro": VAZOU}, "values": []}]}}, lambda f: f.series("up", AGORA, AGORA, 60)),
        ({"items": [{"message": VAZOU}]}, lambda f: f.cluster("/eventos")),
    ],
)
def test_segredo_sai_antes_de_qualquer_uso(responder, resposta, consultar):
    lido = str(consultar(responder(resposta)))

    assert "[segredo]" in lido and "Inventada123" not in lido


def test_segredo_sai_tambem_do_texto_do_erro(responder):
    erro = HTTPError("http://thanos", 400, "", {}, io.BytesIO(json.dumps({"error": VAZOU}).encode()))

    with pytest.raises(FonteFora, match=r"HTTP 400: .*\[segredo\]") as falha:
        responder(erro).series("up", AGORA, AGORA, 60)

    assert "Inventada123" not in str(falha.value)


@pytest.mark.parametrize("servico", ["", "ngo-service"])
def test_logs_so_do_nosso_namespace(monkeypatch, servico):
    enderecos = []
    monkeypatch.setattr(modulo, "_buscar", lambda url: enderecos.append(unquote(url)) or {"data": {"result": []}})

    Fontes("http://thanos", "http://loki", "http://cluster", "http://datadog", CHAVES, "http://github").logs(AGORA, AGORA, servico)

    assert 'service_namespace="solidarytech"' in enderecos[0]


def bruto(id, pai, etapa, ms, status="ok", **extras):
    """Uma etapa como a API devolve, com os campos que não podem sair."""
    casa = {"client_ip": "203.0.113.7", "client_ip_details": {"city": {"name": "Ashburn"}}, **extras.pop("http", {})}
    return {
        "attributes": {
            "trace_id": "t1",
            "span_id": id,
            "parent_id": pai,
            "service": "volunteer-service",
            "resource_name": etapa,
            "start_timestamp": "2026-12-24T22:18:28.401Z",
            "status": status,
            "host": "ip-192-0-2-10",
            "custom": {"duration": ms * 10**6, "http": casa, **extras},
        }
    }


@pytest.fixture
def datadog(monkeypatch):
    def configurar(*respostas):
        fila, pedidos = list(respostas), []

        def urlopen(pedido, timeout, context=None):
            pedidos.append((pedido, json.loads(pedido.data)["data"]["attributes"]))
            return nullcontext(io.StringIO(json.dumps({"data": fila.pop(0)})))

        monkeypatch.setattr(modulo, "urlopen", urlopen)
        return Fontes("http://thanos", "http://loki", "http://cluster", "http://datadog", CHAVES, "http://github"), pedidos

    return configurar


def periodo(consulta, desde, ate):
    return {"query": consulta, "from": desde.isoformat(), "to": ate.isoformat()}


def grupo(compute, **by):
    return {"attributes": {"by": by, "compute": compute}}


def test_trace_sai_so_com_os_campos_da_lista(datadog):
    negado = {"type": "ClientError", "message": VAZOU}
    fontes, pedidos = datadog(
        [grupo({"c0": 281 * 10**6}, trace_id="t1")],
        [
            bruto("2", "1", "Query DynamoDB", 270.67, "error", http={"status_code": "400"}, error=negado),
            bruto("1", "0", "GET /volunteers/<int:ngo_id>", 281.19, "error", http={"status_code": "500"}, error={"type": "500"}),
        ],
    )

    etapas = fontes.traces("volunteer-service", AGORA, AGORA, True)["t1"]

    assert [(e["pai"], e["ms"], e["motivo"]) for e in etapas] == [
        ("1", 270.7, "400 ClientError login recusado, password=[segredo]"),
        ("0", 281.2, "500"),
    ]
    assert not any(proibido in str(etapas) for proibido in ("203.0.113.7", "Ashburn", "192-0-2"))
    assert pedidos[0][1]["filter"]["query"] == "env:prod service:volunteer-service status:error"


def test_datadog_recebe_as_chaves_num_post(datadog):
    fontes, pedidos = datadog([])

    assert fontes.traces("ngo-service", AGORA, AGORA, False) == {}

    # Sem nenhum trace achado, não há segunda pergunta.
    [(pedido, atributos)] = pedidos
    assert pedido.get_method() == "POST" and pedido.full_url == "http://datadog/api/v2/spans/analytics/aggregate"
    assert pedido.get_header("Dd-api-key") == "da-conta" and pedido.get_header("Dd-application-key") == "dos-traces"
    assert atributos["filter"]["query"] == "env:prod service:ngo-service @span.kind:(server OR consumer)"


def test_pergunta_os_mais_lentos_e_depois_as_etapas_deles(datadog):
    fontes, pedidos = datadog([grupo({"c0": 9}, trace_id="t1"), grupo({"c0": 8}, trace_id="t2")], [])

    assert fontes.traces("ngo-service", DESDE, AGORA, False) == {"t1": [], "t2": []}

    maior = {"aggregation": "max", "metric": "@duration"}
    folga = timedelta(minutes=30)
    assert [atributos for _, atributos in pedidos] == [
        {
            "filter": periodo("env:prod service:ngo-service @span.kind:(server OR consumer)", DESDE, AGORA),
            "compute": [maior],
            "group_by": [{"facet": "trace_id", "limit": 3, "sort": {"type": "measure", "order": "desc", **maior}}],
        },
        {
            "filter": periodo("trace_id:(t1 OR t2)", DESDE - folga, AGORA + folga),
            "sort": "timestamp",
            "page": {"limit": 200},
        },
    ]


def test_pergunta_das_etapas_so_dos_servicos_pedidos(datadog):
    fontes, pedidos = datadog([], [])

    fontes.etapas(("ngo-service", "donation-service"), DESDE, AGORA)

    nossos, contar = "env:prod service:(ngo-service OR donation-service)", {"aggregation": "count"}
    grupos = [{"facet": "service", "limit": 10}, {"facet": "resource_name", "limit": 20}]
    assert [atributos for _, atributos in pedidos] == [
        {"filter": periodo(f"{nossos} status:error", DESDE, AGORA), "compute": [contar], "group_by": grupos},
        {
            "filter": periodo(nossos, DESDE, AGORA),
            "compute": [contar, {"aggregation": "pc95", "metric": "@duration"}],
            "group_by": grupos,
        },
    ]


def test_etapas_juntam_o_total_com_as_falhas(datadog):
    fila = {"service": "donation-service", "resource_name": "SQS/SendMessage"}
    banco = {"service": "donation-service", "resource_name": "INSERT"}
    fontes, _ = datadog(
        [grupo({"c0": 41}, **dict(reversed(fila.items())))],
        [grupo({"c0": 120, "c1": 11881498.8}, **fila), grupo({"c0": 364, "c1": 3173828.1}, **banco)],
    )

    etapas = fontes.etapas(("donation-service",), AGORA, AGORA)

    assert [(e["etapa"], e["guardadas"], e["falhas"], e["p95_ms"]) for e in etapas] == [
        ("SQS/SendMessage", 120, 41, 11.9),
        ("INSERT", 364, 0, 3.2),
    ]


def test_recusa_do_datadog_mostra_so_o_codigo(responder):
    corpo = json.dumps({"errors": [f"chave {CHAVES['DD-API-KEY']} inválida"]}).encode()
    erro = HTTPError("http://datadog", 403, "", {}, io.BytesIO(corpo))

    with pytest.raises(FonteFora) as falha:
        responder(erro).etapas(("ngo-service",), AGORA, AGORA)

    assert str(falha.value) == "HTTP 403"


@pytest.mark.parametrize(
    "consultar", [lambda f: f.etapas(("ngo-service",), DESDE, AGORA), lambda f: f.mudancas(ANTES)], ids=["datadog", "github"]
)
def test_resposta_a_conta_gotas_nao_passa_do_prazo(datadog, monkeypatch, consultar):
    class ContaGotas:
        def read(self, _):
            threading.Event().wait(2)
            return b"{}"

    fontes, _ = datadog()
    monkeypatch.setattr(modulo, "TEMPO_LIMITE", 0.05)
    monkeypatch.setattr(modulo, "urlopen", lambda *args, **kwargs: nullcontext(ContaGotas()))
    comeco = time.monotonic()

    with pytest.raises(FonteFora, match="não respondeu"):
        consultar(fontes)

    assert time.monotonic() - comeco < 1


ANTES = datetime(2026, 12, 24, 21, 18, tzinfo=UTC)


def commit(versao, mensagem, *pais, quando="2026-12-24T22:09:45Z", **extras):
    pessoa = {"name": "Alguém", "email": "alguem@exemplo.org", "date": quando}
    return {
        "sha": versao.ljust(40, "0"),
        "commit": {"message": mensagem, "author": pessoa, "committer": pessoa},
        "author": {"login": "alguem"},
        "parents": [{"sha": pai.ljust(40, "0")} for pai in pais],
        **extras,
    }


@pytest.fixture
def github(monkeypatch):
    """Cada resposta vale para os endereços com aquele pedaço; o resto vem vazio."""

    def configurar(respostas):
        pedidos = []

        def urlopen(pedido, timeout, context=None):
            # As chaves são do Datadog: o GitHub não pode recebê-las.
            assert not set(CHAVES.values()) & set(pedido.headers.values())
            endereco = unquote(pedido.full_url)
            pedidos.append(endereco)
            resposta = next((r for pedaco, r in respostas.items() if pedaco in endereco), [])
            if isinstance(resposta, Exception):
                raise resposta
            return nullcontext(io.StringIO(json.dumps(resposta)))

        monkeypatch.setattr(modulo, "urlopen", urlopen)
        return Fontes("http://thanos", "http://loki", "http://cluster", "http://datadog", CHAVES, "http://github"), pedidos

    return configurar


def test_mudancas_sao_so_o_que_entrou_na_main(github):
    merge = "Merge pull request #30 from org/ramo\n\nfeat(infra): índice por ONG"
    fontes, pedidos = github(
        {
            "iac/commits": [
                commit("cccccc3", merge, "aaaaaa1", "bbbbbb2"),
                commit("bbbbbb2", "de dentro do PR", "aaaaaa1"),
                commit("aaaaaa1", "ci: direto na main", "fora000", quando="2026-12-24T21:30:00Z"),
            ],
            "gitops/commits": [
                commit("ddddddd", f"chore: promote x to {'30d46421e3'.ljust(40, 'f')}\n\nOrigem", quando="2026-12-24T22:00:00Z")
            ],
        }
    )

    achadas = fontes.mudancas(ANTES)

    assert achadas == [
        {"repositorio": "solidarytech-iac", "versao": "aaaaaa1", "quando": "2026-12-24T21:30:00Z", "titulo": "ci: direto na main"},
        {"repositorio": "solidarytech-gitops", "versao": "ddddddd", "quando": "2026-12-24T22:00:00Z", "titulo": "chore: promote x to 30d4642"},
        {
            "repositorio": "solidarytech-iac",
            "versao": "cccccc3",
            "quando": "2026-12-24T22:09:45Z",
            "titulo": "feat(infra): índice por ONG (PR #30)",
        },
    ]
    assert pedidos == [
        f"http://github/{repositorio}/commits?sha=main&since=2026-12-24T21:18:00Z&per_page=100"
        for repositorio in modulo.REPOSITORIOS
    ]


def execucao(nome, fim="2026-12-24T22:20:28Z", resultado="success", evento="push"):
    return {
        "name": nome,
        "head_sha": "247f0a8".ljust(40, "0"),
        "run_started_at": "2026-12-24T22:09:49Z",
        "updated_at": fim,
        "status": "completed" if resultado else "in_progress",
        "conclusion": resultado,
        "event": evento,
        "actor": {"login": "alguem"},
    }


def test_terraform_traz_o_que_mexeu_na_aws_no_periodo(github):
    antiga = "2026-12-24T20:00:00Z"
    execucoes = [
        execucao("rodando", fim=antiga, resultado=None),
        execucao("aplicou"),
        execucao("plan", evento="pull_request"),
        execucao("de antes", fim=antiga),
    ]
    fontes, pedidos = github({"actions/runs": {"workflow_runs": execucoes}})

    aplicou = {"versao": "247f0a8", "comecou": "2026-12-24T22:09:49Z"}
    assert fontes.terraform(ANTES) == [
        {"nome": "aplicou", **aplicou, "terminou": "2026-12-24T22:20:28Z", "resultado": "success"},
        {"nome": "rodando", **aplicou, "terminou": None, "resultado": "in_progress"},
    ]
    assert "solidarytech-iac/actions/runs?created=>=2026-12-23T21:18:00Z" in pedidos[0]


def test_destroy_agendado_que_nao_derrubou_nada_fica_de_fora(github):
    execucoes = [
        execucao("rodando", resultado=None, evento="schedule"),
        execucao("chegou de dia", evento="schedule"),
        execucao("parou no meio", resultado="failure", evento="schedule"),
        execucao("à mão", evento="workflow_dispatch"),
    ]
    fontes, _ = github({"actions/runs": {"workflow_runs": execucoes}})

    nomes = [execucao["nome"] for execucao in fontes.terraform(ANTES)]
    assert nomes == ["à mão", "parou no meio (agendado)", "rodando (agendado)"]


def test_execucao_sem_nome_sai_com_o_arquivo(github):
    sem_nome = {**execucao(None), "path": ".github/workflows/x.yml"}
    fontes, _ = github({"actions/runs": {"workflow_runs": [sem_nome]}})

    assert fontes.terraform(ANTES)[0]["nome"] == ".github/workflows/x.yml"


def test_mudanca_aberta_sai_so_com_os_campos_da_lista(github):
    arquivos = [
        {"filename": "infra/iam.tf", "additions": 9, "deletions": 2, "patch": f"+ {VAZOU}", "blob_url": "http://x"},
        {"filename": "logo.png", "additions": 0, "deletions": 0},
    ]
    respostas = {
        "solidarytech-gitops/compare/main...247f0a8": {"ahead_by": 0},
        "solidarytech-gitops/commits/247f0a8": commit("247f0a8", "ci: x", files=arquivos),
    }
    fontes, _ = github(respostas)

    aberta = fontes.mudanca("solidarytech-gitops", "247f0a8")

    assert aberta == fontes.abrir("solidarytech-gitops", "247f0a8")
    assert aberta == {
        "versao": "247f0a8",
        "quando": "2026-12-24T22:09:45Z",
        "titulo": "ci: x",
        "arquivos": [
            {"nome": "infra/iam.tf", "mais": 9, "menos": 2, "diff": "+ login recusado, password=[segredo]"},
            {"nome": "logo.png", "mais": 0, "menos": 0, "diff": ""},
        ],
    }


@pytest.mark.parametrize(("comparacao", "erro"), [({"ahead_by": 2}, FonteFora), ({}, KeyError)])
def test_commit_fora_da_main_nao_e_aberto(github, comparacao, erro):
    fontes, pedidos = github({"compare": comparacao, "commits": commit("66d30c3", "texto de fora", files=[])})

    with pytest.raises(erro):
        fontes.mudanca("solidarytech-iac", "66d30c3")

    assert len(pedidos) == 1


@pytest.mark.parametrize(("restam", "motivo"), [("0", "acabaram os pedidos desta hora, 60 sem senha"), ("41", "HTTP 403")])
def test_recusa_do_github_diz_o_motivo_sem_o_nosso_ip(github, restam, motivo):
    corpo = io.BytesIO(json.dumps({"message": "API rate limit exceeded for 203.0.113.7."}).encode())
    fontes, _ = github({"commits": HTTPError("http://github", 403, "", {"x-ratelimit-remaining": restam}, corpo)})

    with pytest.raises(FonteFora) as falha:
        fontes.mudancas(ANTES)

    assert str(falha.value) == motivo


def test_github_sem_conexao_segue_com_o_motivo(github):
    fontes, _ = github({"commits": URLError(ConnectionRefusedError())})

    with pytest.raises(FonteFora, match="sem conexão"):
        fontes.mudancas(ANTES)


def test_titulo_enorme_nao_perde_o_numero_do_pr(github):
    merge = "Merge pull request #30 from org/ramo\n\n" + "x" * 300
    fontes, _ = github({"commits/cccccc3": {**commit("cccccc3", merge), "files": []}})

    assert fontes.abrir("solidarytech-iac", "cccccc3")["titulo"] == "x" * 200 + " (PR #30)"
