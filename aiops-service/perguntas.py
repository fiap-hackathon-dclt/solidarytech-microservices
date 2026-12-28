import logging
import re
import time
from collections import Counter
from datetime import datetime, timedelta

from fontes import LIMITE_DE_LINHAS, FonteFora

log = logging.getLogger(__name__)

SERVICOS = ("donation-service", "ngo-service", "volunteer-service", "analytics-service")
UMA_HORA = timedelta(hours=1)
CINCO_MIN = timedelta(minutes=5)

METRICA = "http_server_request_duration_seconds"
DOS_SERVICOS = 'exported_job=~"solidarytech/.*"'
TRAFEGO = f"60 * sum by (exported_job) (rate({METRICA}_count{{{DOS_SERVICOS}}}[5m]))"
ERROS = f'60 * sum by (exported_job) (rate({METRICA}_count{{{DOS_SERVICOS}, http_response_status_code=~"5.."}}[5m]))'
P95 = f"histogram_quantile(0.95, sum by (exported_job, le) (rate({METRICA}_bucket{{{DOS_SERVICOS}}}[5m])))"

# O que ainda não tem fonte: entra nas próximas etapas (ADR 0099).
SEM_FONTE_AINDA = "AWS (próxima etapa)"


def fazer(alerta, fontes, agora):
    desde = agora - UMA_HORA
    antes = alerta.inicio - UMA_HORA
    roteiro = {
        "servicos_agora": ("Thanos", lambda: _servicos(fontes, agora)),
        "servicos_antes": ("Thanos, 1 h antes do alerta", lambda: _servicos(fontes, antes)),
        "etapas_agora": ("Datadog", lambda: fontes.etapas(SERVICOS, agora - CINCO_MIN, agora)),
        "etapas_antes": ("Datadog, 1 h antes do alerta", lambda: fontes.etapas(SERVICOS, antes - CINCO_MIN, antes)),
        "logs": ("Loki", lambda: _logs(fontes, desde, agora)),
        "deployments": ("cluster, deployments", lambda: _deployments(fontes, desde)),
        "pods": ("cluster, pods", lambda: _pods(fontes, desde)),
        "eventos": ("cluster, eventos", lambda: _eventos(fontes, desde)),
        "mudancas": ("GitHub, mudanças", lambda: fontes.mudancas(antes)),
        "terraform": ("GitHub, Terraform", lambda: fontes.terraform(antes)),
    }
    fatos = {"passos": [], "nao_vi": []}
    for pergunta, (fonte, responder) in roteiro.items():
        comeco = time.monotonic()
        resposta, falha = None, ""
        try:
            resposta = responder()
        except FonteFora as erro:
            falha = str(erro)
        except Exception:
            log.exception("Resposta inesperada: %s", fonte)
            falha = "resposta inesperada"
        if falha:
            fatos["nao_vi"].append(f"{fonte}: {falha}")
        fatos[pergunta] = resposta
        fatos["passos"].append(
            {
                "pergunta": pergunta,
                "fonte": fonte,
                "resposta": resposta,
                "falha": falha,
                "duracao_ms": round((time.monotonic() - comeco) * 1000),
            }
        )
    for servico, medida in (fatos["servicos_agora"] or {}).items():
        if medida is None:
            fatos["nao_vi"].append(f"erro e demora do {servico}: sem tráfego para medir")
    fatos["nao_vi"].append(SEM_FONTE_AINDA)
    return fatos


def _servicos(fontes, instante):
    trafego = fontes.metricas(TRAFEGO, instante)
    erros = fontes.metricas(ERROS, instante)
    p95 = fontes.metricas(P95, instante)
    return {s: _medida(trafego.get(s), erros.get(s, 0), p95.get(s)) for s in SERVICOS}


def _medida(trafego, erros, p95):
    if not trafego:
        return None
    # Sem nenhum erro o Thanos devolve vazio, e não zero: com tráfego, vazio é 0%.
    return {
        "por_minuto": round(trafego) if trafego >= 10 else round(trafego, 1),
        "erro_pct": round(100 * erros / trafego, 2),
        "p95_ms": None if p95 is None else round(p95 * 1000),
    }


def _logs(fontes, desde, ate):
    linhas = fontes.logs(desde, ate)
    return {
        "total": len(linhas),
        "cortado": len(linhas) >= LIMITE_DE_LINHAS,
        "grupos": [{k: g[k] for k in ("servico", "vezes", "texto")} for g in agrupar(linhas, 5)],
    }


def agrupar(linhas, quantos):
    grupos = {}
    for servico, linha, quando in linhas:
        texto = linha[:300]
        # Id, IP e horário mudam a cada linha: sem trocá-los, nada se repetiria.
        chave = (servico, re.sub(r"[\w-]*\d[\w-]*", "#", texto))
        grupo = grupos.setdefault(
            chave, {"servico": servico, "vezes": 0, "texto": texto, "primeira": quando, "ultima": quando}
        )
        grupo["vezes"] += 1
        grupo["primeira"], grupo["ultima"] = min(grupo["primeira"], quando), max(grupo["ultima"], quando)
    return sorted(grupos.values(), key=lambda g: -g["vezes"])[:quantos]


def _deployments(fontes, desde):
    resposta = {}
    for item in fontes.cluster("/apis/apps/v1/namespaces/solidarytech/deployments"):
        condicoes = {c["type"]: c for c in item["status"].get("conditions", [])}
        # Muda a cada versão, inclusive num rollback, e não muda quando um pod reinicia.
        mudou = condicoes.get("Progressing", {}).get("lastUpdateTime")
        recente = mudou is not None and _hora(mudou) >= desde
        imagem = item["spec"]["template"]["spec"]["containers"][0]["image"]
        resposta[item["metadata"]["name"]] = {
            "prontos": item["status"].get("readyReplicas", 0),
            "esperados": item["spec"]["replicas"],
            "deploy": {"quando": mudou, "versao": imagem.rpartition(":")[2][:7]} if recente else None,
        }
    return resposta


def _pods(fontes, desde):
    problemas = []
    for pod in fontes.cluster("/api/v1/namespaces/solidarytech/pods"):
        for container in pod["status"].get("containerStatuses", []):
            parado = container["state"].get("waiting")
            if parado:
                problemas.append({"pod": pod["metadata"]["name"], "problema": parado.get("reason", "parado")})
            fim = container.get("lastState", {}).get("terminated")
            if fim and fim.get("finishedAt") and _hora(fim["finishedAt"]) >= desde:
                problemas.append({"pod": pod["metadata"]["name"], "problema": f"reiniciou ({fim.get('reason', '?')})"})
    return problemas


def _eventos(fontes, desde):
    vezes = Counter()
    for evento in fontes.cluster("/api/v1/namespaces/solidarytech/events?fieldSelector=type%3DWarning"):
        quando = evento.get("lastTimestamp") or evento.get("eventTime") or evento["metadata"]["creationTimestamp"]
        if _hora(quando) >= desde:
            chave = (evento["involvedObject"]["name"], evento["reason"], evento.get("message", "")[:200])
            vezes[chave] += evento.get("count") or 1
    return [{"objeto": o, "motivo": m, "texto": t, "vezes": n} for (o, m, t), n in vezes.most_common(5)]


def _hora(texto):
    return datetime.fromisoformat(texto)
