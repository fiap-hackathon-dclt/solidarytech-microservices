import json
from datetime import timedelta
from types import SimpleNamespace

from conftest import AGORA, INICIO
from memoria import BRASILIA, DIA


def test_cada_linha_tem_o_seu_prazo(memoria, tabela, alerta):
    fatos = {"passos": [{"pergunta": "logs", "fonte": "Loki", "resposta": {"total": 2}, "falha": "", "duracao_ms": 8}]}

    memoria.reservar(alerta, "msg-1", AGORA)
    memoria.guardar(alerta, "msg-1", fatos, "texto", AGORA, 3)

    dias = {
        tipo: (tabela.do_tipo(tipo)[0]["expira_em"] - int(AGORA.timestamp())) / DIA
        for tipo in ("ALERTA#", "ANALISE#", "MES#")
    }
    assert dias == {"ALERTA#": 2, "ANALISE#": 30, "MES#": 365}


def test_conclusao_fica_no_mes_do_alerta(memoria, tabela, alerta):
    memoria.guardar(alerta, "msg-1", {"passos": []}, "texto", AGORA, 3)

    (conclusao,) = tabela.do_tipo("MES#")
    inicio = INICIO.astimezone(BRASILIA)
    assert conclusao["PK"] == f"MES#{inicio:%Y-%m}"
    assert conclusao["SK"].endswith("-03:00#msg-1")


def test_gravar_duas_vezes_nao_duplica(memoria, tabela, alerta):
    for atraso in (0, 600):
        memoria.guardar(alerta, "msg-1", {"passos": []}, "texto", AGORA + timedelta(seconds=atraso), 3)

    assert len(tabela.linhas) == 1


def test_resposta_vira_texto_porque_o_dynamodb_nao_aceita_float(memoria, tabela, alerta):
    fatos = {"passos": [{"pergunta": "p", "fonte": "f", "resposta": {"erro_pct": 0.5}, "falha": "", "duracao_ms": 1}]}

    memoria.guardar(alerta, "msg-1", fatos, "texto", AGORA, 3)

    assert json.loads(tabela.do_tipo("ANALISE#")[0]["resposta"]) == {"erro_pct": 0.5}


def test_registro_de_um_pr_abre_e_sai_sem_email(memoria, tabela, alerta):
    linhas = "main.go\n@@ -5,10 +5,14 @@ import (\n+// autor:\nmaria.silva@exemplo.com.br"
    fatos = {"passos": [{"pergunta": "prs", "fonte": "f", "resposta": {"l": linhas}, "falha": "", "duracao_ms": 1}]}
    diagnostico = {"hipotese": "O trecho\n@@ -5,10 +5,14 @@ é de\nmaria.silva@exemplo.com.br"}
    investigacao = SimpleNamespace(passos=[], diagnostico=diagnostico, falha="")
    modelo = SimpleNamespace(nome="modelo", tokens=1, gasto=0)

    memoria.guardar(alerta, "msg-1", fatos, "texto", AGORA, 3, investigacao, modelo)

    assert json.loads(tabela.do_tipo("ANALISE#")[0]["resposta"]) == {
        "l": "main.go\n@@ -5,10 +5,14 @@ import (\n+// autor:\n[e-mail]"
    }
    assert json.loads(tabela.do_tipo("MES#")[0]["diagnostico"]) == {
        "hipotese": "O trecho\n@@ -5,10 +5,14 @@ é de\n[e-mail]"
    }


def test_campos_de_texto_tambem_saem_sem_email(memoria, tabela, alerta):
    passo = {"pergunta": "de maria@exemplo.com", "fonte": "f", "resposta": "", "falha": "maria@exemplo.com", "duracao_ms": 1}

    memoria.guardar(alerta, "msg-1", {"passos": [passo]}, "para maria@exemplo.com", AGORA, 3)

    (gravado,), (resumo,) = tabela.do_tipo("ANALISE#"), tabela.do_tipo("MES#")
    assert (gravado["pergunta"], gravado["falha"]) == ("de [e-mail]", "[e-mail]")
    assert resumo["mensagem_slack"] == "para [e-mail]"
