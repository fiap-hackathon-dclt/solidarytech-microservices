from datetime import timedelta

import perguntas
from conftest import AGORA, INICIO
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
    assert fatos["nao_vi"] == [perguntas.SEM_FONTE_AINDA]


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
    fontes.fora = dict.fromkeys(("thanos", "datadog", "loki", "deployments", "pods", "events", "github"), fora)

    fatos = fazer(alerta, fontes)

    assert len(fatos["nao_vi"]) == 11
    assert all(p["falha"] == "sem conexão" for p in fatos["passos"])


def test_resposta_inesperada_nao_derruba_a_analise(alerta, fontes):
    fontes.fora = {"pods": KeyError("status")}

    assert "cluster, pods: resposta inesperada" in fazer(alerta, fontes)["nao_vi"]


def test_erros_repetidos_viram_uma_linha_com_a_contagem(alerta, fontes):
    fontes.linhas = [("donation-service", f"pedido {n}: conexão recusada por 10.0.0.{n}:5432") for n in range(41)]
    fontes.linhas.append(("ngo-service", "tempo esgotado"))

    logs = fazer(alerta, fontes)["logs"]

    assert logs["total"] == 42
    assert [(g["servico"], g["vezes"]) for g in logs["grupos"]] == [("donation-service", 41), ("ngo-service", 1)]


def test_so_o_deploy_da_ultima_hora_aparece(alerta, fontes):
    fontes.objetos["deployments"] = [deployment(mudou=20), deployment("ngo-service", mudou=90)]

    deployments = fazer(alerta, fontes)["deployments"]

    assert deployments["donation-service"]["deploy"]["versao"] == "cb0ab43"
    assert deployments["ngo-service"]["deploy"] is None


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
