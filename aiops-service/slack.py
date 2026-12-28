import json
import logging
import time
from collections import Counter
from datetime import datetime
from functools import partial
from http.client import HTTPException, InvalidURL
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from memoria import BRASILIA
from prazo import com_prazo

log = logging.getLogger(__name__)

TENTATIVAS = 3
TEMPO_LIMITE = 10
CONFIANCA = {"alta": "alta", "media": "média", "baixa": "baixa"}
MAX_ETAPAS = 5
# Etapa rara some sozinha: sem isto, viraria alarme falso.
MIN_PARA_SUMIR = 10
MAX_MUDANCAS = 5
RESULTADO = {"success": "terminou bem", "failure": "falhou", "cancelled": "foi cancelado"}


class SlackRecusou(Exception):
    pass


def enviar(url, texto):
    corpo = json.dumps({"text": texto}).encode()
    for tentativa in range(1, TENTATIVAS + 1):
        motivo, insistir = _tentar(url, corpo)
        if not motivo:
            return
        log.warning("Slack, tentativa %s: %s", tentativa, motivo)
        if not insistir or tentativa == TENTATIVAS:
            break
        # Esperar aqui custa segundos; devolver o alerta à fila refaz e cobra a análise inteira.
        time.sleep(2**tentativa)
    raise SlackRecusou(motivo)


def _tentar(url, corpo):
    # Só o motivo sai daqui: o endereço do webhook é segredo, e o erro original o levaria para o log.
    try:
        com_prazo(TEMPO_LIMITE, partial(_postar, url, corpo))
        return "", False
    except HTTPError as erro:
        return f"HTTP {erro.code}", erro.code == 429 or erro.code >= 500
    except (ValueError, InvalidURL) as erro:
        return type(erro).__name__, False
    except (OSError, HTTPException) as erro:
        return type(erro).__name__, True


def _postar(url, corpo):
    with urlopen(Request(url, data=corpo, headers={"Content-Type": "application/json"}), timeout=TEMPO_LIMITE):
        pass


def montar(alerta, fatos, agora, investigacao=None, aviso=""):
    diagnostico = investigacao.diagnostico if investigacao else None
    tipo = "Diagnóstico" if diagnostico else "Fatos"
    linhas = [
        f"*{tipo}: {_limpo(alerta.titulo)}* · {alerta.severidade} · desde {_desde(alerta.inicio, agora)}",
        *(_diagnostico(diagnostico) if diagnostico else []),
        *_servicos(alerta, fatos),
        *_etapas(fatos),
        *_logs(fatos["logs"]),
        *_cluster(alerta, fatos),
        *_mudancas(alerta, fatos, agora),
        f"*Não consegui ver:* {'; '.join(fatos['nao_vi'] + _nao_viu(diagnostico))}",
        *([f"*Sem hipótese:* {_limpo(investigacao.falha)}"] if investigacao and investigacao.falha else []),
        *([f":warning: {aviso}"] if aviso else []),
        "_Quem confirma o diagnóstico é o analista._",
    ]
    return "\n".join(linhas)


def _diagnostico(d):
    if d["confianca"] == "sem_hipotese":
        linhas = [f"*Não achei a causa.* {_limpo(d['hipotese'])}"]
    else:
        linhas = [f"*Hipótese* (confiança {CONFIANCA[d['confianca']]}): {_limpo(d['hipotese'])}"]
    linhas += [f"• {_limpo(evidencia)}" for evidencia in d["evidencias"]]
    if d["recomendacao"]:
        linhas.append(f"*Confirme antes:* {_limpo(d['confirmar_antes'])}")
        linhas.append(f"*Recomendação da IA, não é certeza:* {_limpo(d['recomendacao'])}")
    elif d["confirmar_antes"]:
        linhas.append(f"*O que conferir:* {_limpo(d['confirmar_antes'])}")
    return [*linhas, "", "*Fatos*"]


def _nao_viu(diagnostico):
    return [_limpo(item) for item in diagnostico["nao_consegui_ver"]] if diagnostico else []


def _servicos(alerta, fatos):
    agora, antes = fatos["servicos_agora"], fatos["servicos_antes"] or {}
    if agora is None:
        return []
    linhas, normais = [], []
    for servico, medida in agora.items():
        if servico != alerta.servico and _normal(medida, antes.get(servico)):
            normais.append(_curto(servico))
        else:
            linha = f"*{servico}:* {_medida(medida, antes.get(servico))}"
            linhas.insert(0, linha) if servico == alerta.servico else linhas.append(linha)
    if normais:
        linhas.append(f"*Vizinhos normais:* {', '.join(normais)}")
    return linhas


def _normal(medida, antes):
    if medida is None or medida["erro_pct"] >= 1:
        return False
    p95 = medida["p95_ms"] or 0
    return p95 <= 100 or (antes is not None and p95 <= 2 * (antes["p95_ms"] or 0))


def _medida(medida, antes):
    if medida is None:
        return "nenhum pedido agora" + (f" (antes {_n(antes['por_minuto'])}/min)" if antes else "")
    partes = [
        f"{_n(medida['erro_pct'])}% de erro" + (f" (antes {_n(antes['erro_pct'])}%)" if antes else ""),
        f"{_n(medida['por_minuto'])} pedidos/min" + (f" (antes {_n(antes['por_minuto'])})" if antes else ""),
    ]
    if medida["p95_ms"] is not None:
        comparado = antes and antes["p95_ms"] is not None
        partes.append(
            f"p95 de {_tempo(medida['p95_ms'])}" + (f" (antes {_tempo(antes['p95_ms'])})" if comparado else "")
        )
    return ", ".join(partes) + ("" if antes else ", sem medida de antes")


def _etapas(fatos):
    agora, antes = fatos["etapas_agora"], fatos["etapas_antes"] or []
    if agora is None:
        return []
    if not agora:
        return ["*Etapas:* nenhum trace nos últimos 5 min" + (f" (antes {_vezes(len(antes), 'etapa')})" if antes else "")]
    era = {_quem(e): e for e in antes}
    piores = sorted(agora, key=lambda e: (-e["falhas"], -e["p95_ms"]))
    ruins = [_etapa(e, era.get(_quem(e))) for e in piores if _ruim(e, era.get(_quem(e)))]
    parados, sumidas = _sumidas(agora, antes)
    # As sumidas por último: são muitas numa queda, e cortariam a falha que explica o motivo.
    linhas = parados + ruins + sumidas
    if not linhas:
        return ["*Etapas:* nenhuma com falha ou mais lenta" + ("" if antes else ", sem medida de antes")]
    resto = [f"• e mais {len(linhas) - MAX_ETAPAS}"] if len(linhas) > MAX_ETAPAS else []
    return ["*Etapas que pedem atenção:*", *linhas[:MAX_ETAPAS], *resto]


def _quem(etapa):
    return etapa["servico"], etapa["etapa"]


def _ruim(etapa, antes):
    return etapa["falhas"] or (etapa["p95_ms"] > 100 and (antes is None or etapa["p95_ms"] > 2 * antes["p95_ms"]))


def _etapa(etapa, antes):
    p95 = f"p95 de {_tempo(round(etapa['p95_ms']))}"
    if etapa["falhas"]:
        falhas = f"{_vezes(etapa['falhas'], 'falha')} em {_vezes(etapa['guardadas'], 'guardada')}"
        partes = [falhas + (f" (antes {antes['falhas']})" if antes else ""), p95]
    else:
        partes = [f"{p95} em {_vezes(etapa['guardadas'], 'guardada')}"]
    partes[-1] += f" (antes {_tempo(round(antes['p95_ms']))})" if antes else ", sem medida de antes"
    return f"• {_curto(etapa['servico'])}, {_limpo(etapa['etapa'][:60])}: {', '.join(partes)}"


def _sumidas(agora, antes):
    ativos, vistas = {e["servico"] for e in agora}, {_quem(e) for e in agora}
    sumidas = [e for e in antes if _quem(e) not in vistas and e["guardadas"] >= MIN_PARA_SUMIR]
    parados = Counter(e["servico"] for e in sumidas if e["servico"] not in ativos)
    return [f"• {_curto(servico)}: nenhuma etapa agora (antes {vezes})" for servico, vezes in parados.items()], [
        f"• {_curto(e['servico'])}, {_limpo(e['etapa'][:60])}: nenhuma agora (antes {e['guardadas']} guardadas)"
        for e in sumidas
        if e["servico"] in ativos
    ]


def _logs(logs):
    if logs is None:
        return []
    if not logs["grupos"]:
        return ["*Logs:* nenhum erro na última hora"]
    total = f"{logs['total']} ou mais" if logs["cortado"] else str(logs["total"])
    return [f"*Logs:* {total} erros na última hora"] + [
        f"• {g['vezes']}x {_curto(g['servico'])}: {_limpo(g['texto'])}" for g in logs["grupos"]
    ]


def _cluster(alerta, fatos):
    partes = []
    if fatos["deployments"] is not None:
        for nome, d in fatos["deployments"].items():
            if nome == alerta.servico or d["prontos"] < d["esperados"]:
                partes.append(f"{_curto(nome)} com {d['prontos']} de {d['esperados']} pods prontos")
        deploys = [
            f"deploy do {_curto(nome)} às {_hora(datetime.fromisoformat(d['deploy']['quando']))} ({d['deploy']['versao']})"
            for nome, d in fatos["deployments"].items()
            if d["deploy"]
        ]
        partes += deploys or ["nenhum deploy na última hora"]
    if fatos["pods"] is not None:
        partes += [f"{p['pod']}: {p['problema']}" for p in fatos["pods"]] or ["nenhum reinício"]
    linhas = [f"*Cluster:* {', '.join(partes)}"] if partes else []
    return linhas + [
        f"• {e['vezes']}x {e['objeto']}: {e['motivo']}, {_limpo(e['texto'])}" for e in fatos["eventos"] or []
    ]


def _mudancas(alerta, fatos, agora):
    mudancas, terraform = fatos["mudancas"], fatos["terraform"]
    linhas = [(m["quando"], f"{m['repositorio']}: {_limpo(m['titulo'])}") for m in mudancas or []]
    linhas += [(t["comecou"], f"Terraform, {_limpo(t['nome'])}: {_fim(t, agora)}") for t in terraform or []]
    if not linhas:
        # Só diz que nada mudou quando viu os dois.
        return [] if None in (mudancas, terraform) else ["*Mudanças:* nenhuma desde 1 h antes do alerta"]
    linhas = [f"• {_desde(datetime.fromisoformat(quando), agora)}, {texto}" for quando, texto in sorted(linhas)]
    antes = [f"• e mais {len(linhas) - MAX_MUDANCAS} antes destas"] if len(linhas) > MAX_MUDANCAS else []
    return ["*Mudanças, desde 1 h antes do alerta:*", *antes, *linhas[-MAX_MUDANCAS:]]


def _fim(execucao, agora):
    if not execucao["terminou"]:
        return "ainda não terminou"
    resultado = RESULTADO.get(execucao["resultado"], execucao["resultado"])
    return f"{resultado} às {_desde(datetime.fromisoformat(execucao['terminou']), agora)}"


def _limpo(texto):
    # O Slack lê <...> como link ou menção: um log com <!channel> chamaria o canal inteiro.
    return " ".join(texto.split()).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _curto(servico):
    return servico.removesuffix("-service")


def _vezes(quantas, nome):
    return f"{quantas} {nome}{'' if quantas == 1 else 's'}"


def _n(valor):
    return f"{valor:g}".replace(".", ",")


def _tempo(ms):
    return f"{ms} ms" if ms < 1000 else f"{_n(round(ms / 1000, 1))} s"


def _hora(momento):
    return momento.astimezone(BRASILIA).strftime("%Hh%M")


def _desde(inicio, agora):
    dia = inicio.astimezone(BRASILIA)
    return _hora(inicio) + ("" if dia.date() == agora.astimezone(BRASILIA).date() else f" de {dia:%d/%m}")
