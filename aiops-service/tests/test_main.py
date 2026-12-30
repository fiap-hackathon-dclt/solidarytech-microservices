import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

import fontes as modulo_fontes
import main as modulo
from conftest import AGORA, SEM_IA, ModeloFalso, entregar, mensagem, pedir
from fontes import TEMPO_LIMITE, FonteFora, Fontes
from main import OBRIGATORIAS, _modelo, _numero, main, processar
from memoria import HORA, Memoria
from modelo import IaFora, SemTempo
from slack import SlackRecusou


def test_alerta_novo_vai_ao_slack_grava_e_apaga(fila, memoria, fontes, slack, tabela):
    processar(fila, memoria, fontes, slack, SEM_IA)

    slack.assert_called_once()
    assert "não dá para doar" in slack.call_args.args[0]
    assert len(tabela.do_tipo("ANALISE#msg-1")) == 14
    assert len(tabela.do_tipo("MES#")) == 1
    fila.apagar.assert_called_once()


def test_fila_vazia_termina_sem_fazer_nada(fila, memoria, fontes, slack):
    fila.receber.return_value = None

    processar(fila, memoria, fontes, slack, SEM_IA)

    slack.assert_not_called()
    fila.apagar.assert_not_called()


def test_alerta_repetido_e_apagado_sem_analise(fila, memoria, fontes, slack):
    processar(fila, memoria, fontes, slack, SEM_IA)
    fila.receber.return_value = mensagem("msg-2")

    processar(fila, memoria, fontes, slack, SEM_IA)

    slack.assert_called_once()
    assert fila.apagar.call_count == 2


def test_alerta_diferente_sempre_e_analisado(fila, memoria, fontes, slack):
    processar(fila, memoria, fontes, slack, SEM_IA)
    fila.receber.return_value = mensagem("msg-2", alerta="donation-sonda-caminho")

    processar(fila, memoria, fontes, slack, SEM_IA)

    assert slack.call_count == 2


def test_mesmo_alerta_volta_a_ser_analisado_depois_de_uma_hora(fila, memoria, fontes, slack, tabela):
    processar(fila, memoria, fontes, slack, SEM_IA)
    tabela.linhas[("ALERTA#donation-sonda", "CONTROLE")]["reservado_em"] -= HORA + 60
    fila.receber.return_value = mensagem("msg-2")

    processar(fila, memoria, fontes, slack, SEM_IA)

    assert slack.call_count == 2


def test_slack_recusando_deixa_a_mensagem_na_fila(fila, memoria, fontes, slack, tabela):
    slack.side_effect = SlackRecusou("HTTP 500")

    with pytest.raises(SlackRecusou):
        processar(fila, memoria, fontes, slack, SEM_IA)

    fila.apagar.assert_not_called()
    assert tabela.do_tipo("ANALISE#") == []


def test_nova_tentativa_da_mesma_mensagem_e_analisada(fila, memoria, fontes, slack):
    slack.side_effect = [SlackRecusou("HTTP 500"), None]
    with pytest.raises(SlackRecusou):
        processar(fila, memoria, fontes, slack, SEM_IA)

    processar(fila, memoria, fontes, slack, SEM_IA)

    assert slack.call_count == 2
    fila.apagar.assert_called_once()


def test_volta_ao_normal_e_apagada_sem_analise(fila, memoria, fontes, slack, tabela):
    fila.receber.return_value = mensagem(estado="resolved")

    processar(fila, memoria, fontes, slack, SEM_IA)

    slack.assert_not_called()
    assert tabela.linhas == {}
    fila.apagar.assert_called_once()


@pytest.mark.parametrize("corpo", ["não é json", json.dumps({"alerta": "sem os outros campos"})])
def test_mensagem_ilegivel_fica_na_fila(fila, memoria, fontes, slack, corpo):
    fila.receber.return_value = MagicMock(corpo=corpo)

    with pytest.raises((ValueError, KeyError)):
        processar(fila, memoria, fontes, slack, SEM_IA)

    fila.apagar.assert_not_called()


@pytest.mark.parametrize(
    "erro",
    [
        ClientError({"Error": {"Code": "AccessDeniedException"}}, "PutItem"),
        EndpointConnectionError(endpoint_url="https://dynamodb"),
    ],
)
def test_tabela_fora_do_ar_nao_segura_o_aviso(fila, fontes, slack, erro):
    tabela = MagicMock()
    tabela.put_item.side_effect = tabela.update_item.side_effect = erro

    processar(fila, Memoria(tabela), fontes, slack, SEM_IA)

    slack.assert_called_once()
    fila.apagar.assert_called_once()


def test_variavel_faltando_diz_qual(monkeypatch, caplog):
    for nome in OBRIGATORIAS:
        monkeypatch.setenv(nome, "x")
    monkeypatch.delenv("LOKI_URL")

    with pytest.raises(SystemExit):
        main()

    assert "LOKI_URL" in caplog.text
    assert "THANOS_URL" not in caplog.text


def test_com_a_ia_sai_uma_mensagem_so_com_a_hipotese(fila, memoria, fontes, slack, tabela):
    modelo = ModeloFalso([pedir("ver_cluster", tipo="pods", nome="")], entregar())

    processar(fila, memoria, fontes, slack, modelo)

    slack.assert_called_once()
    texto = slack.call_args.args[0]
    assert texto.index("*Hipótese* (confiança média)") < texto.index("*Fatos*") < texto.index("*Cluster:*")
    assert "o banco, na AWS" in texto
    assert len(tabela.do_tipo("ANALISE#msg-1")) == 15
    assert tabela.do_tipo("MES#")[0]["custo_usd"] == modelo.gasto


def test_ia_fora_manda_os_fatos_e_diz_por_que(fila, memoria, fontes, slack):
    processar(fila, memoria, fontes, slack, ModeloFalso(IaFora("a OpenAI recusou a chave")))

    texto = slack.call_args.args[0]
    assert texto.startswith("*Fatos:") and "*Sem hipótese:* a OpenAI recusou a chave" in texto
    fila.apagar.assert_called_once()


def test_email_nao_chega_ao_slack_nem_a_tabela(fila, memoria, fontes, slack, tabela):
    fontes.linhas = [("volunteer-service", "falhou para maria@exemplo.org")]
    logs = pedir("buscar_logs", servico="volunteer-service", inicio_min=5, fim_min=0, contem="", so_erros=True)
    modelo = ModeloFalso([logs], entregar(hipotese="O e-mail maria@exemplo.org é inválido."))

    processar(fila, memoria, fontes, slack, modelo)

    assert "maria@" in str(modelo.conversas)
    assert "maria@" not in slack.call_args.args[0] + str(tabela.linhas)


def test_texto_da_ia_nao_chama_o_canal(fila, memoria, fontes, slack):
    processar(fila, memoria, fontes, slack, ModeloFalso(entregar(hipotese="<!channel> veja")))

    assert "<!channel>" not in slack.call_args.args[0]


def test_aviso_de_gasto_so_a_partir_do_limite(fila, memoria, fontes, slack, tabela):
    processar(fila, memoria, fontes, slack, ModeloFalso(entregar()))
    assert "já gastou" not in slack.call_args.args[0]

    tabela.linhas[("GASTO", "OPENAI")]["usd"] = Decimal("3.995")
    fila.receber.return_value = mensagem("msg-2", alerta="outro")
    processar(fila, memoria, fontes, slack, ModeloFalso(entregar()))

    assert "A IA já gastou US$ 4,00" in slack.call_args.args[0]


def test_sem_a_chave_seguem_os_fatos_com_o_motivo(fila, memoria, fontes, slack, tabela, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    processar(fila, memoria, fontes, slack, _modelo())

    texto = slack.call_args.args[0]
    assert texto.startswith("*Fatos:") and "*Sem hipótese:* a chave da OpenAI não está cadastrada" in texto
    assert len(tabela.do_tipo("ANALISE#msg-1")) == 14


@pytest.mark.parametrize(
    "precos", ["entrada: 0,10", '{"entrada": 0.10}', '{"entrada":"x","cache":1,"gravacao":1,"saida":1}', "[]"]
)
def test_preco_errado_nao_segura_os_fatos(fila, memoria, fontes, slack, monkeypatch, precos):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-teste")
    monkeypatch.setenv("OPENAI_PRECOS", precos)

    processar(fila, memoria, fontes, slack, _modelo())

    assert "OPENAI_PRECOS" in slack.call_args.args[0]


def test_com_a_chave_o_modelo_nasce_com_os_precos(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-teste")

    modelo = _modelo()

    assert modelo.nome == "gpt-6-luna"
    assert modelo._precos["saida"] == Decimal("0.5")


def test_limite_errado_vira_o_padrao(monkeypatch, caplog):
    monkeypatch.setenv("IA_AVISO_USD", "4,50")

    assert _numero("IA_AVISO_USD", "4") == 4
    assert "IA_AVISO_USD" in caplog.text


def test_erro_depois_do_slack_nao_repete_a_analise(fila, memoria, fontes, slack, tabela):
    modelo = ModeloFalso(entregar())
    # O boto levanta TypeError, e não ClientError, para um número quebrado.
    modelo.tokens = 10.5

    processar(fila, memoria, fontes, slack, modelo)

    slack.assert_called_once()
    fila.apagar.assert_called_once()


def test_tabela_lenta_desiste_logo(monkeypatch):
    for nome in OBRIGATORIAS:
        monkeypatch.setenv(nome, "http://x")
    abrir = MagicMock()
    monkeypatch.setattr(modulo.boto3, "resource", abrir)
    monkeypatch.setattr(modulo.boto3, "client", MagicMock())
    monkeypatch.setattr(modulo, "processar", MagicMock())

    main()

    config = abrir.call_args.kwargs["config"]
    assert (config.connect_timeout + config.read_timeout) * config.retries["total_max_attempts"] <= 20


def test_no_pior_caso_o_aviso_sai_antes_do_fim_do_job(fila, memoria, fontes, slack, relogio):
    """O GitHub no último segundo de cada pedido, as outras fontes mudas, e a OpenAI e a tabela no limite delas."""

    def muda(*args, **kwargs):
        relogio.agora += TEMPO_LIMITE
        raise FonteFora("não respondeu em 10 s")

    def datadog_mudo(*args, **kwargs):
        # São dois pedidos: o primeiro pode responder no último segundo.
        relogio.agora += TEMPO_LIMITE
        muda()

    fontes.metricas = fontes.logs = fontes.series = fontes.cluster = muda
    fontes.etapas = fontes.traces = datadog_mudo
    fontes.aws.mudancas = fontes.aws.estado_do_banco = fontes.aws.medidas = muda

    def no_limite(pedidos, resposta):
        def responder(*_):
            relogio.agora += TEMPO_LIMITE * pedidos
            return resposta

        return responder

    mudou = {"repositorio": "solidarytech-iac", "quando": "2026-12-28T18:00:00Z", "titulo": "fix: x"}
    fontes.mudancas = no_limite(3, [{**mudou, "versao": str(n) * 7} for n in range(4)])
    fontes.terraform, fontes.abrir = no_limite(1, []), no_limite(1, {**mudou, "arquivos": []})
    traces = pedir("buscar_traces", servico="ngo-service", inicio_min=60, fim_min=0, so_erros=False)
    modelo = ModeloFalso([traces] * 9, SemTempo("a OpenAI não respondeu a tempo"))
    original = modelo.pedir

    def devagar(*args):
        relogio.agora += max(args[-1], 0) if modelo.conversas else 30
        return original(*args)

    modelo.pedir = devagar
    comeco = relogio.agora

    processar(fila, memoria, fontes, slack, modelo)

    slack.assert_called_once()
    # Ela ainda teve tempo de concluir.
    assert modelo.prazos[0] > 0
    # O resto do Job: 20 s esperando a fila, 40 s de tabela e 36 s de Slack, com as três tentativas.
    assert relogio.agora - comeco + 96 <= 480 - 60


@pytest.fixture
def abrir_fontes(monkeypatch):
    for nome in OBRIGATORIAS:
        monkeypatch.setenv(nome, "http://x")
    for nome in ("DD_SITE", "DD_API_KEY", "DD_APP_KEY"):
        monkeypatch.delenv(nome, raising=False)
    monkeypatch.setattr(modulo, "boto3", MagicMock())
    monkeypatch.setattr(modulo, "processar", MagicMock())
    monkeypatch.setattr(modulo, "Fontes", MagicMock())
    return modulo.Fontes


def test_cada_chave_do_datadog_vai_no_seu_lugar(abrir_fontes, monkeypatch):
    for nome, valor in {"DD_SITE": "datadoghq.eu", "DD_API_KEY": "da-conta", "DD_APP_KEY": "dos-traces"}.items():
        monkeypatch.setenv(nome, valor)

    main()

    esperado = ("https://api.datadoghq.eu", {"DD-API-KEY": "da-conta", "DD-APPLICATION-KEY": "dos-traces"})
    assert abrir_fontes.call_args.args[3:5] == esperado


def test_sem_as_chaves_do_datadog_o_servico_ainda_comeca(abrir_fontes):
    main()

    assert abrir_fontes.call_args.args[3:5] == ("https://api.datadoghq.com", {"DD-API-KEY": "", "DD-APPLICATION-KEY": ""})
    modulo.processar.assert_called_once()


def test_datadog_recusando_a_chave_nao_segura_o_slack(fila, memoria, fontes, slack):
    fontes.fora = {"datadog": FonteFora("HTTP 401")}

    processar(fila, memoria, fontes, slack, SEM_IA)

    assert "Datadog: HTTP 401" in slack.call_args.args[0]
    fila.apagar.assert_called_once()


@pytest.mark.parametrize("contagens", [(None, 1), ([], 1), ("muitas", 1), (1, None)])
def test_contagem_estranha_do_datadog_nao_segura_o_slack(fila, memoria, fontes, slack, monkeypatch, contagens):
    def etapas(*args):
        # Falhas e total. Só um vem estranho, para uma conferência não cobrir a falta da outra.
        respostas = iter(contagens)

        def buscar(*args, **kwargs):
            by = {"service": "ngo-service", "resource_name": "GET /ngos"}
            return {"data": [{"attributes": {"by": by, "compute": {"c0": next(respostas), "c1": 10**6}}}]}

        monkeypatch.setattr(modulo_fontes, "_buscar", buscar)
        return Fontes("", "", "", "", {}, "").etapas(*args)

    fontes.etapas = etapas

    processar(fila, memoria, fontes, slack, SEM_IA)

    assert "Datadog: resposta inesperada" in slack.call_args.args[0]
    fila.apagar.assert_called_once()


@pytest.mark.parametrize(
    ("trocado", "endereco"), [({}, "https://api.github.com/repos/fiap-hackathon-dclt"), ({"GITHUB_URL": "http://x"}, "http://x")]
)
def test_o_endereco_do_github_tem_padrao(abrir_fontes, monkeypatch, trocado, endereco):
    for nome, valor in trocado.items():
        monkeypatch.setenv(nome, valor)

    main()

    assert abrir_fontes.call_args.args[5] == endereco


@pytest.mark.parametrize("motivo", [FonteFora("HTTP 503"), KeyError("sha")])
def test_github_fora_nao_segura_o_slack(fila, memoria, fontes, slack, motivo):
    fontes.fora = {"github": motivo}

    processar(fila, memoria, fontes, slack, SEM_IA)

    assert "GitHub, mudanças: " in slack.call_args.args[0]
    fila.apagar.assert_called_once()


def test_cada_cliente_da_aws_no_seu_lugar_e_com_limite(abrir_fontes):
    modulo.boto3.client.side_effect = lambda nome, **_: nome

    main()

    aws = abrir_fontes.call_args.args[6]
    assert (aws._cloudtrail, aws._cloudwatch, aws._rds) == ("cloudtrail", "cloudwatch", "rds")

    abertos = {chamada.args[0]: chamada.kwargs for chamada in modulo.boto3.client.call_args_list}
    assert set(abertos) == {"sqs", "cloudtrail", "cloudwatch", "rds"}
    assert abertos["cloudwatch"]["config"] is abertos["rds"]["config"] is modulo.TABELA
    trilha = abertos["cloudtrail"]["config"]
    assert (trilha.connect_timeout, trilha.read_timeout) == (5, 5)
    assert trilha.retries == {"total_max_attempts": 8, "mode": "standard"}


@pytest.mark.parametrize("motivo", [FonteFora("AccessDenied"), KeyError("Events")])
def test_aws_fora_nao_segura_o_slack(fila, memoria, fontes, slack, motivo):
    fontes.fora = dict.fromkeys(("cloudtrail", "rds", "cloudwatch"), motivo)

    processar(fila, memoria, fontes, slack, SEM_IA)

    texto = slack.call_args.args[0]
    assert all(f"AWS, {nome}: " in texto for nome in ("mudanças", "estado dos bancos", "bancos e filas"))
    fila.apagar.assert_called_once()


def test_a_hora_da_configuracao_vai_do_cluster_ate_o_slack(fila, memoria, fontes, slack):
    merge, deploy = (f"{AGORA - timedelta(minutes=m):%Y-%m-%dT%H:%M:%SZ}" for m in (14, 10))
    mudanca = {"versao": "aaaaaaa", "quando": merge, "titulo": "feat: x (PR #1)"}
    arquivo = {"nome": "apps/donation-service/values-prod.yaml", "mais": 1, "menos": 0, "diff": "+x"}
    fontes.entraram = [{"repositorio": "solidarytech-gitops", **mudanca}]
    fontes.abrir = lambda *_: {**mudanca, "arquivos": [arquivo]}
    fontes.objetos["deployments"] = [
        {
            "metadata": {"name": "donation-service"},
            "spec": {"replicas": 2, "template": {"spec": {"containers": [{"image": "donation-service:cb0ab43"}]}}},
            "status": {"readyReplicas": 2, "conditions": [{"type": "Progressing", "status": "True", "lastUpdateTime": deploy}]},
        }
    ]
    vistos = [{"versao": versao, "parecer": "causa", "motivo": "x"} for versao in ("aaaaaaa", "cb0ab43")]

    processar(fila, memoria, fontes, slack, ModeloFalso(entregar(prs=vistos)))

    linha = slack.call_args.args[0].partition("PR #1 do solidarytech-gitops>")[2].partition("\n")[0]
    assert linha.startswith(", entrou às ") and ", no cluster às " in linha
