import threading
import time
from contextlib import nullcontext
from datetime import timedelta
from urllib.error import HTTPError, URLError

import pytest

import perguntas
import slack
from conftest import AGORA, DIAGNOSTICO, etapa_medida
from fontes import FonteFora
from investigacao import Investigacao

WEBHOOK = "https://hooks.exemplo/segredo"


@pytest.fixture(autouse=True)
def esperas(monkeypatch):
    feitas = []
    monkeypatch.setattr(slack.time, "sleep", feitas.append)
    return feitas


def montar(alerta, fontes):
    return slack.montar(alerta, perguntas.fazer(alerta, fontes, AGORA), AGORA)


def test_mensagem_com_tudo_normal(alerta, fontes):
    texto = montar(alerta, fontes)

    assert "*donation-service:* 0% de erro (antes 0%), 95 pedidos/min (antes 95), p95 de 6 ms (antes 6 ms)" in texto
    assert "*Vizinhos normais:* ngo, volunteer, analytics" in texto
    assert "*Logs:* nenhum erro na última hora" in texto
    assert "nenhum deploy na última hora, nenhum reinício" in texto
    assert texto.endswith("_Quem confirma o diagnóstico é o analista._")


def test_vizinho_com_erro_sai_da_lista_de_normais(alerta, fontes):
    fontes.erros = {"ngo-service": 47.5}

    texto = montar(alerta, fontes)

    assert "*ngo-service:* 50% de erro" in texto
    assert "*Vizinhos normais:* volunteer, analytics" in texto


def test_servico_do_alerta_vem_primeiro_mesmo_sem_trafego(alerta, fontes):
    fontes.trafego = {"ngo-service": 196.0}

    linhas = montar(alerta, fontes).splitlines()

    assert linhas[1] == "*donation-service:* nenhum pedido agora"


def test_fonte_fora_aparece_no_que_nao_consegui_ver(alerta, fontes):
    fontes.fora = {"thanos": FonteFora("HTTP 503"), "loki": FonteFora("sem conexão")}

    texto = montar(alerta, fontes)

    assert "*Não consegui ver:* Thanos: HTTP 503; Thanos, 1 h antes do alerta: HTTP 503; Loki: sem conexão" in texto
    assert "*Logs:*" not in texto


def test_log_nao_consegue_chamar_o_canal(alerta, fontes):
    fontes.linhas = [("ngo-service", "falhou <!channel>\nna linha 2")]

    texto = montar(alerta, fontes)

    assert "<!channel>" not in texto
    assert "falhou &lt;!channel&gt; na linha 2" in texto


def test_alerta_de_ontem_mostra_o_dia(alerta):
    assert " de " in slack._desde(AGORA - timedelta(days=1), AGORA)
    assert " de " not in slack._desde(AGORA, AGORA)


def test_endereco_quebrado_nao_aparece_no_erro():
    with pytest.raises(slack.SlackRecusou) as recusa:
        slack.enviar("https://hooks.exemplo/seg redo", "texto")

    assert "redo" not in str(recusa.value)
    assert recusa.value.__context__ is None


@pytest.mark.parametrize(
    "erro", [HTTPError(WEBHOOK, 403, "", {}, None), URLError("sem rota"), ValueError(f"unknown url type: {WEBHOOK}")]
)
def test_recusa_do_slack_nao_mostra_o_endereco(monkeypatch, erro):
    def urlopen(*args, **kwargs):
        raise erro

    monkeypatch.setattr(slack, "urlopen", urlopen)

    with pytest.raises(slack.SlackRecusou) as recusa:
        slack.enviar(WEBHOOK, "texto")

    assert "segredo" not in str(recusa.value)
    assert recusa.value.__context__ is None


def responder(monkeypatch, *respostas):
    fila, pedidos = list(respostas), []

    def urlopen(pedido, timeout):
        pedidos.append(pedido)
        resposta = fila.pop(0)
        if isinstance(resposta, Exception):
            raise resposta
        return nullcontext()

    monkeypatch.setattr(slack, "urlopen", urlopen)
    return pedidos


@pytest.mark.parametrize("passageiro", [HTTPError(WEBHOOK, 429, "", {}, None), HTTPError(WEBHOOK, 503, "", {}, None), URLError("x")])
def test_recusa_passageira_nao_joga_a_analise_fora(monkeypatch, esperas, passageiro):
    pedidos = responder(monkeypatch, passageiro, None)

    slack.enviar(WEBHOOK, "texto")

    assert len(pedidos) == 2 and esperas == [2]


def test_desiste_na_terceira(monkeypatch):
    pedidos = responder(monkeypatch, *[HTTPError(WEBHOOK, 429, "", {}, None)] * 3)

    with pytest.raises(slack.SlackRecusou, match="HTTP 429"):
        slack.enviar(WEBHOOK, "texto")

    assert len(pedidos) == 3


def test_endereco_recusado_nao_insiste(monkeypatch):
    pedidos = responder(monkeypatch, HTTPError(WEBHOOK, 404, "", {}, None))

    with pytest.raises(slack.SlackRecusou, match="HTTP 404"):
        slack.enviar(WEBHOOK, "texto")

    assert len(pedidos) == 1


def test_slack_mudo_nao_passa_do_prazo(monkeypatch):
    monkeypatch.setattr(slack, "TEMPO_LIMITE", 0.05)
    monkeypatch.setattr(slack, "urlopen", lambda *args, **kwargs: threading.Event().wait(2))
    comeco = time.monotonic()

    with pytest.raises(slack.SlackRecusou, match="TimeoutError"):
        slack.enviar(WEBHOOK, "texto")

    assert time.monotonic() - comeco < 1


def etapas(alerta, fontes):
    """Só as linhas das etapas."""
    linhas = montar(alerta, fontes).splitlines()
    comeco = next(n for n, linha in enumerate(linhas) if linha.startswith("*Etapas"))
    fim = next(n for n, linha in enumerate(linhas) if linha.startswith("*Logs"))
    return linhas[comeco:fim]


def test_etapas_normais_ocupam_uma_linha(alerta, fontes):
    # Acima de 100 ms, mas igual a antes: é o normal dela.
    fontes.etapas_agora = fontes.etapas_antes = [etapa_medida(p95_ms=400)]

    assert etapas(alerta, fontes) == ["*Etapas:* nenhuma com falha ou mais lenta"]


def test_so_as_etapas_ruins_aparecem_com_a_pior_primeiro(alerta, fontes):
    fontes.etapas_antes += [etapa_medida("analytics-service", "GET", falhas=5, p95_ms=27)]
    fontes.etapas_agora = [
        etapa_medida("ngo-service", "GET /ngos", p95_ms=9),
        etapa_medida("ngo-service", "SELECT", p95_ms=2400.0, guardadas=1),
        etapa_medida("analytics-service", "GET", falhas=5, p95_ms=310),
        etapa_medida("donation-service", "SQS/SendMessage", falhas=41, p95_ms=5012.3),
    ]

    assert etapas(alerta, fontes) == [
        "*Etapas que pedem atenção:*",
        "• donation, SQS/SendMessage: 41 falhas em 120 guardadas (antes 0), p95 de 5 s (antes 12 ms)",
        "• analytics, GET: 5 falhas em 120 guardadas (antes 5), p95 de 310 ms (antes 27 ms)",
        "• ngo, SELECT: p95 de 2,4 s em 1 guardada, sem medida de antes",
    ]


def test_servico_e_etapa_que_sumiram_aparecem(alerta, fontes):
    fontes.etapas_antes = [
        etapa_medida("donation-service", "POST /donations"),
        etapa_medida("donation-service", "SQS/SendMessage"),
        etapa_medida("ngo-service", "GET /ngos"),
        etapa_medida("ngo-service", "SELECT", guardadas=88),
        etapa_medida("ngo-service", "Rara", guardadas=9),
    ]
    fontes.etapas_agora = [etapa_medida("ngo-service", "GET /ngos", falhas=1)]

    assert etapas(alerta, fontes) == [
        "*Etapas que pedem atenção:*",
        "• donation: nenhuma etapa agora (antes 2)",
        "• ngo, GET /ngos: 1 falha em 120 guardadas (antes 0), p95 de 12 ms (antes 12 ms)",
        "• ngo, SELECT: nenhuma agora (antes 88 guardadas)",
    ]


def test_sem_o_antes_a_linha_diz_isso(alerta, fontes):
    fontes.etapas_antes = []

    assert etapas(alerta, fontes) == ["*Etapas:* nenhuma com falha ou mais lenta, sem medida de antes"]


def test_corte_das_etapas_e_avisado(alerta, fontes):
    fontes.etapas_agora += [etapa_medida("ngo-service", f"GET /{n}", falhas=n) for n in range(1, 9)]

    linhas = etapas(alerta, fontes)

    assert len(linhas) == 7 and "GET /8: 8 falhas" in linhas[1] and linhas[-1] == "• e mais 3"


def test_falta_de_trace_nao_vira_tudo_normal(alerta, fontes):
    fontes.etapas_agora = []

    assert etapas(alerta, fontes) == ["*Etapas:* nenhum trace nos últimos 5 min (antes 1 etapa)"]


def acoes(alerta, fontes, **mudancas):
    """As linhas entre as evidências e os fatos."""
    feita = Investigacao(diagnostico={**DIAGNOSTICO, **mudancas})
    linhas = slack.montar(alerta, perguntas.fazer(alerta, fontes, AGORA), AGORA, feita).splitlines()
    return linhas[3 : linhas.index("*Fatos*") - 1]


def test_primeiro_confirmar_e_depois_a_recomendacao(alerta, fontes):
    assert acoes(alerta, fontes) == [
        "*Confirme antes:* Ver o estado do banco.",
        "*Recomendação da IA, não é certeza:* Voltar a versão pelo gitops. Risco: perde a correção de ontem.",
    ]


def test_sem_recomendacao_fica_so_o_que_conferir(alerta, fontes):
    assert acoes(alerta, fontes, recomendacao="") == ["*O que conferir:* Ver o estado do banco."]


def test_sem_nada_a_conferir_a_linha_nao_sai_vazia(alerta, fontes):
    assert acoes(alerta, fontes, confirmar_antes="", recomendacao="") == []


@pytest.mark.parametrize(
    "mudancas",
    [{"recomendacao": "avise <!channel>"}, {"confirmar_antes": "<!channel>"}, {"confirmar_antes": "<!channel>", "recomendacao": ""}],
)
def test_acoes_da_ia_nao_conseguem_chamar_o_canal(alerta, fontes, mudancas):
    linhas = "\n".join(acoes(alerta, fontes, **mudancas))

    assert "&lt;!channel&gt;" in linhas and "<!channel>" not in linhas


def mudou(minutos, titulo="fix: x", repositorio="solidarytech-iac"):
    return {"repositorio": repositorio, "versao": "247f0a8", "quando": _ha(minutos), "titulo": titulo}


def rodou(minutos, resultado="success", terminou=5):
    fim = None if terminou is None else _ha(terminou)
    return {"nome": "IaC — Apply", "versao": "247f0a8", "comecou": _ha(minutos), "terminou": fim, "resultado": resultado}


def _ha(minutos):
    return (AGORA - timedelta(minutes=minutos)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as(minutos):
    return slack._desde(AGORA - timedelta(minutes=minutos), AGORA)


def mudancas(texto):
    linhas = texto.splitlines()
    comeco = next(n for n, linha in enumerate(linhas) if linha.startswith("*Mudanças"))
    return [linhas[comeco], *(linha for linha in linhas[comeco + 1 :] if linha.startswith("•"))]


def test_mudancas_e_terraform_na_ordem_do_relogio(alerta, fontes):
    fontes.entraram = [mudou(30, "feat: <!channel> (PR #30)"), mudou(20, "chore: promote", "solidarytech-gitops")]
    fontes.execucoes = [rodou(25), rodou(24, "failure"), rodou(23, "timed_out"), rodou(10, "in_progress", None)]

    assert mudancas(montar(alerta, fontes)) == [
        "*Mudanças, desde 1 h antes do alerta:*",
        "• e mais 1 antes destas",
        f"• {_as(25)}, Terraform, IaC — Apply: terminou bem às {_as(5)}",
        f"• {_as(24)}, Terraform, IaC — Apply: falhou às {_as(5)}",
        f"• {_as(23)}, Terraform, IaC — Apply: timed_out às {_as(5)}",
        f"• {_as(20)}, solidarytech-gitops: chore: promote",
        f"• {_as(10)}, Terraform, IaC — Apply: ainda não terminou",
    ]


def test_titulo_de_mudanca_nao_chama_o_canal(alerta, fontes):
    fontes.entraram = [mudou(30, "feat: <!channel>")]

    assert mudancas(montar(alerta, fontes))[1] == f"• {_as(30)}, solidarytech-iac: feat: &lt;!channel&gt;"


def test_nenhuma_mudanca_e_dito(alerta, fontes):
    assert "*Mudanças:* nenhuma desde 1 h antes do alerta" in montar(alerta, fontes)


def test_sem_ver_o_github_nao_diz_que_nada_mudou(alerta, fontes):
    fontes.fora = {"github": FonteFora("acabaram os pedidos desta hora, 60 sem senha")}

    texto = montar(alerta, fontes)

    assert "*Mudanças" not in texto
    assert "GitHub, mudanças: acabaram os pedidos" in texto and "GitHub, Terraform: acabaram os pedidos" in texto


@pytest.mark.parametrize("visto", ["mudancas", "terraform"])
def test_vendo_so_metade_do_github_nao_diz_que_nada_mudou(alerta, fontes, visto):
    fatos = perguntas.fazer(alerta, fontes, AGORA)
    fatos[visto] = None

    assert "*Mudanças" not in slack.montar(alerta, fatos, AGORA)
