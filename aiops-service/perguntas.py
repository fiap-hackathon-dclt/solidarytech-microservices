import logging
import re
import time
from collections import Counter
from datetime import datetime, timedelta

import prs
from aws import BANCOS, RECURSOS, de_automacao
from fontes import LIMITE_DE_LINHAS, FonteFora

log = logging.getLogger(__name__)

SERVICOS = ("donation-service", "ngo-service", "volunteer-service", "analytics-service")
UMA_HORA = timedelta(hours=1)
CINCO_MIN = timedelta(minutes=5)
SETE_DIAS = timedelta(days=7)

METRICA = "http_server_request_duration_seconds"
DOS_SERVICOS = 'exported_job=~"solidarytech/.*"'
TRAFEGO = f"60 * sum by (exported_job) (rate({METRICA}_count{{{DOS_SERVICOS}}}[5m]))"
ERROS = f'60 * sum by (exported_job) (rate({METRICA}_count{{{DOS_SERVICOS}, http_response_status_code=~"5.."}}[5m]))'
P95 = f"histogram_quantile(0.95, sum by (exported_job, le) (rate({METRICA}_bucket{{{DOS_SERVICOS}}}[5m])))"

DEPLOYMENTS = "/apis/apps/v1/namespaces/solidarytech/deployments"
ROLLOUTS = "/apis/argoproj.io/v1alpha1/namespaces/solidarytech/rollouts"
PODS = "/api/v1/namespaces/solidarytech/pods"
MARCA_DA_VERSAO = "rollouts-pod-template-hash"

MAX_POR_GRUPO = 3
# De uma pessoa, a IA pode abrir quase todas: a que importa pode ser a primeira.
MAX_DE_PESSOA = 20


def fazer(alerta, fontes, agora):
    desde = agora - UMA_HORA
    antes = alerta.inicio - UMA_HORA
    fatos = {"passos": [], "nao_vi": []}
    roteiro = {
        "servicos_agora": ("Thanos", lambda: _servicos(fontes, agora)),
        "servicos_antes": ("Thanos, 1 h antes do alerta", lambda: _servicos(fontes, antes)),
        "etapas_agora": ("Datadog", lambda: fontes.etapas(SERVICOS, agora - CINCO_MIN, agora)),
        "etapas_antes": ("Datadog, 1 h antes do alerta", lambda: fontes.etapas(SERVICOS, antes - CINCO_MIN, antes)),
        "logs": ("Loki", lambda: _logs(fontes, desde, agora)),
        "deployments": ("cluster, deployments", lambda: _deployments(fontes, fatos, antes)),
        "pods": ("cluster, pods", lambda: _pods(fontes, desde)),
        "eventos": ("cluster, eventos", lambda: _eventos(fontes, desde)),
        "mudancas": ("GitHub, mudanças", lambda: _mudancas(fontes, fatos, alerta.inicio)),
        "terraform": ("GitHub, Terraform", lambda: fontes.terraform(antes)),
        "prs": ("GitHub, PRs", lambda: _prs(fontes, fatos, alerta.servico, antes)),
        "mudancas_aws": ("AWS, mudanças", lambda: _mudancas_aws(fontes, antes)),
        "bancos": ("AWS, estado dos bancos", lambda: _bancos(fontes)),
        "medidas_aws": ("AWS, bancos e filas", lambda: _medidas_aws(fontes, antes, alerta.inicio, agora)),
    }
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
    fatos["prs"] = fatos["prs"] or prs.NENHUM
    if fatos["mudancas"] is not None:
        # A falha se repete em todos os que vieram depois dela, e a da lista já saiu: basta uma.
        fatos["nao_vi"] += {f"GitHub, PR sem abrir: {pr['falha']}" for pr in fatos["prs"]["abertos"] if pr["falha"]}
    fatos["nao_vi"] += _lacunas_da_aws(fatos)
    for servico, medida in (fatos["servicos_agora"] or {}).items():
        if medida is None:
            fatos["nao_vi"].append(f"erro e demora do {servico}: sem tráfego para medir")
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


def _deployments(fontes, fatos, desde):
    resposta = {}
    for item in fontes.cluster(DEPLOYMENTS):
        condicoes = {c["type"]: c for c in item["status"].get("conditions", [])}
        # Muda a cada versão, inclusive num rollback, e não muda quando um pod reinicia.
        mudou = condicoes.get("Progressing", {}).get("lastUpdateTime")
        recente = mudou is not None and _hora(mudou) >= desde
        versao = _versao(item["spec"]["template"])
        resposta[item["metadata"]["name"]] = {
            "prontos": item["status"].get("readyReplicas", 0),
            "esperados": item["spec"]["replicas"],
            "versao": versao,
            "deploy": {"quando": mudou, "versao": versao} if recente else None,
        }
    try:
        rollouts = fontes.cluster(ROLLOUTS)
        pods = fontes.cluster(PODS) if rollouts else []
    except FonteFora as erro:
        # Os que têm Deployment ainda podem ser vistos.
        faltam = [servico for servico in SERVICOS if servico not in resposta]
        fatos["nao_vi"].append(f"cluster, {', '.join(faltam) or 'rollouts'}: {erro}")
        return resposta
    return resposta | {item["metadata"]["name"]: _rollout(item, pods, desde) for item in rollouts}


def _rollout(item, pods, desde):
    """No blue/green há duas versões de pé, e só conta a que recebe usuário. A do Git pode estar em teste, ou barrada."""
    estado = item.get("status", {})
    do_git, atende = _versao(item["spec"]["template"]), peso_da_nova(estado) > 0
    no_ar = estado.get("currentPodHash" if atende else "stableRS")
    atendem = [
        pod
        for pod in pods
        if no_ar and _rotulos(pod).get(MARCA_DA_VERSAO) == no_ar and "deletionTimestamp" not in pod["metadata"]
    ]
    versao = _versao(atendem[0]) if atendem else do_git if atende else ""
    # Aqui a condição Progressing também muda quando um pod cai: a hora do deploy é a de nascimento dos pods.
    horas = [pod["metadata"]["creationTimestamp"] for pod in atendem]
    # Pod recriado nasce depois de a troca terminar: aí vale a hora em que ela terminou.
    horas += [c["lastTransitionTime"] for c in estado.get("conditions", []) if c["type"] == "Completed" and c["status"] == "True"]
    chegou = min(horas, default=None)
    recente = chegou is not None and _hora(chegou) >= desde
    return {
        "prontos": sum(map(_pronto, atendem)),
        "esperados": item["spec"]["replicas"],
        "versao": versao,
        "deploy": {"quando": chegou, "versao": versao} if recente else None,
        **({} if atende else {"nova": {"versao": do_git, "troca": situacao(estado)}}),
    }


def peso_da_nova(estado):
    """Quantos % dos pedidos vão para a versão do Git."""
    # Na primeira subida do dia ainda não existe a estável, e fora de uma troca as duas são a mesma.
    if estado.get("stableRS") in (None, "", estado.get("currentPodHash")):
        return 100
    return estado.get("canary", {}).get("weights", {}).get("canary", {}).get("weight", 0)


def situacao(estado):
    return ": ".join(parte for parte in (estado.get("phase"), estado.get("message")) if parte)


def _versao(molde):
    return molde["spec"]["containers"][0]["image"].rpartition(":")[2][:7]


def _rotulos(pod):
    return pod["metadata"].get("labels", {})


def _pronto(pod):
    return any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"].get("conditions", []))


def _mudancas(fontes, fatos, inicio):
    # Uma piora lenta pode vir de dias atrás. A semana só serve para escolher os PRs: a lista da mensagem segue curta.
    fatos["da_semana"] = fontes.mudancas(inicio - SETE_DIAS)
    return [m for m in fatos["da_semana"] if _hora(m["quando"]) >= inicio - UMA_HORA]


def _prs(fontes, fatos, servico, desde):
    # Sem a lista, ainda dá para abrir a versão que está no cluster.
    return prs.abrir(fontes, fatos.get("da_semana", []), fatos["deployments"] or {}, servico, desde)


def _pods(fontes, desde):
    problemas = []
    for pod in fontes.cluster(PODS):
        # A cópia que o k6 testa antes da troca não atende usuário.
        if _rotulos(pod).get("ambiente") == "teste":
            continue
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


def _mudancas_aws(fontes, desde):
    mudancas, faltou = fontes.aws.mudancas(desde)
    grupos = {}
    # Na subida do ambiente são centenas: uma linha para cada uma esconderia o resto.
    for m in mudancas:
        grupos.setdefault((m["quem"], m["servico"], bool(m["falha"])), []).append(m)
    return {
        "faltou": faltou,
        "grupos": [
            {
                "quem": quem,
                "servico": servico,
                "vezes": len(delas),
                "de": delas[0]["quando"],
                "ate": delas[-1]["quando"],
                "acoes": dict(Counter(m["acao"] for m in delas)),
                "falhas": sorted({m["falha"] for m in delas} - {""}),
                "ultimas": [
                    {c: m[c] for c in ("id", "quando", "acao", "recurso", "falha")}
                    for m in delas[-(MAX_POR_GRUPO if de_automacao(quem) else MAX_DE_PESSOA) :]
                ],
            }
            for (quem, servico, _), delas in grupos.items()
        ],
    }


def _bancos(fontes):
    estados, falhas = {}, []
    for banco in BANCOS:
        try:
            estados[banco] = fontes.aws.estado_do_banco(banco)
        except FonteFora as erro:
            estados[banco] = None
            falhas.append(erro)
    # O erro de um não pode esconder o estado do outro.
    if len(falhas) == len(BANCOS):
        raise falhas[0]
    return estados


def _medidas_aws(fontes, antes, inicio, agora):
    series = fontes.aws.medidas(list(RECURSOS), antes - CINCO_MIN, agora, 300)
    return {
        recurso: {medida: _pontas(medida, pontos, antes, inicio, agora) for medida, pontos in medidas.items()}
        for recurso, medidas in series.items()
    }


def _pontas(medida, pontos, antes, inicio, agora):
    # Um banco fora do ar para de medir: o último valor seria velho, e pareceria o de agora.
    novos = [valor for quando, valor in pontos if quando >= agora - 3 * CINCO_MIN]
    velhos = [valor for quando, valor in pontos if quando <= antes + CINCO_MIN]
    # Um pico que já baixou ainda pode ser a causa.
    no_alerta = [valor for quando, valor in pontos if quando >= inicio - CINCO_MIN] + novos[-1:]
    pior = min if "livre" in medida else max
    return {
        "agora": novos[-1] if novos else None,
        "antes": velhos[0] if velhos else None,
        "pior": pior(no_alerta, default=None),
    }


def _lacunas_da_aws(fatos):
    lacunas = []
    if fatos["mudancas_aws"] and fatos["mudancas_aws"]["faltou"]:
        lacunas.append(f"AWS, mudanças: {fatos['mudancas_aws']['faltou']}")
    sem_estado = [banco for banco, estado in (fatos["bancos"] or {}).items() if estado is None]
    if sem_estado:
        lacunas.append(f"AWS, estado: {', '.join(sem_estado)}")
    sem_medida = [
        recurso for recurso, medidas in (fatos["medidas_aws"] or {}).items() if any(v["agora"] is None for v in medidas.values())
    ]
    if sem_medida:
        lacunas.append(f"AWS, sem medida agora: {', '.join(sem_medida)}")
    return lacunas


def _hora(texto):
    return datetime.fromisoformat(texto)
