import json
import logging
import re
import time
from collections import Counter
from datetime import datetime, timedelta
from functools import partial
from http.client import HTTPException, InvalidURL
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from aws import DO_CLUSTER, DO_TERRAFORM, RECURSOS, de_automacao
from memoria import BRASILIA
from prazo import com_prazo
from prs import PROMOCAO, hora_do_deploy

log = logging.getLogger(__name__)

TENTATIVAS = 3
TEMPO_LIMITE = 10
CONFIANCA = {"alta": "alta", "media": "média", "baixa": "baixa"}
SEM_CAUSA = {"sem_hipotese": "Não achei a causa.", "alarme_falso": "Parece alarme falso."}
MAX_ETAPAS = 5
# Etapa rara some sozinha: sem isto, viraria alarme falso.
MIN_PARA_SUMIR = 10
MAX_MUDANCAS = 5
MAX_ACOES = 4
APAGA = re.compile(r"^(?:Delete|Remove|Revoke|Detach|Terminate|Stop|Disable|Schedule\w*Deletion)")
# O que o CloudTrail leva para mostrar uma mudança.
ATRASO_DA_AWS = timedelta(minutes=5)
PR = re.compile(r"PR #(\d+) do ([\w-]+)")
# Só estes saem descritos: os outros viram uma contagem.
PARECER = {"causa": "*causa*", "nao_sei": "não dá para dizer"}
# O banco segue atendendo enquanto faz o backup do dia.
BANCO_NO_AR = ("available", "backing-up")
FILA_DE_FALHAS = "fila de falhas"
FRASES = {
    "cpu_pct": "CPU de {}%",
    "conexoes": "{} conexões",
    "disco_livre_gb": "{} GB livres",
    "memoria_livre_mb": "{} MB de memória livre",
    "esperando": "{} mensagens",
    "mais_antiga_min": "a mais antiga há {} min",
}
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
    # Só resume quando a IA diz que é alarme falso e o código também não vê problema.
    detalhar = _ha_problema(fatos) or not diagnostico or diagnostico["confianca"] != "alarme_falso"
    nao_vi = fatos["nao_vi"] + _nao_viu(diagnostico)
    linhas = [
        f"*{tipo}: {_limpo(alerta.titulo)}* · {alerta.severidade} · desde {_desde(alerta.inicio, agora)}",
        *(_diagnostico(diagnostico, fatos, agora) if diagnostico else []),
        *_servicos(alerta, fatos),
        *_etapas(fatos),
        *_logs(fatos["logs"]),
        *_cluster(alerta, fatos, detalhar),
        *_bancos_e_filas(fatos),
        *_mudancas(fatos, agora, detalhar),
        *([f"*Não consegui ver:* {'; '.join(nao_vi)}"] if nao_vi else []),
        *([f"*Sem hipótese:* {_limpo(investigacao.falha)}"] if investigacao and investigacao.falha else []),
        *([f":warning: {aviso}"] if aviso else []),
        "_Quem confirma o diagnóstico é o analista._",
    ]
    return "\n".join(linhas)


def _diagnostico(d, fatos, agora):
    if d["confianca"] in SEM_CAUSA:
        linhas = [f"*{SEM_CAUSA[d['confianca']]}* {_limpo(d['hipotese'])}"]
    else:
        linhas = [f"*Hipótese* (confiança {CONFIANCA[d['confianca']]}): {_limpo(d['hipotese'])}"]
        linhas += [f"• {_limpo(evidencia)}" for evidencia in d["evidencias"]]
    if d["reverter"] or d["recomendacao"]:
        reverter = [f"reverter o {_com_link(d['reverter'])}."] if d["reverter"] else []
        linhas.append(f"*Confirme antes:* {_limpo(d['confirmar_antes'])}")
        linhas.append("*Recomendação da IA, não é certeza:*")
        linhas.append(f"• *Agora:* {' '.join([*reverter, _limpo(d['recomendacao'])]).strip()}")
        if d["correcao"]:
            linhas.append(f"• *Depois, com calma:* {_limpo(d['correcao'])}")
    elif d["confirmar_antes"]:
        linhas.append(f"*O que conferir:* {_limpo(d['confirmar_antes'])}")
    return [*linhas, *_prs(d["prs"], fatos, agora), "", "*Fatos*"]


def _prs(pareceres, fatos, agora):
    suspeitos = [pr for pr in pareceres if pr["parecer"] in PARECER]
    vistos = [pr for pr in pareceres if pr["parecer"] == "sem_relacao"]
    # O que ninguém olhou não pode passar por "sem relação": sai com o link, para a pessoa abrir.
    sem_analise = [_com_link(pr["nome"]) for pr in pareceres if pr not in suspeitos and pr not in vistos]
    em_parte, sobraram = sum(pr["em_parte"] for pr in vistos), fatos["prs"]["sobraram"]
    resto = []
    if vistos:
        quantos = f"{'mais ' if suspeitos else ''}{len(vistos)}{f' ({em_parte} só em parte)' if em_parte else ''}"
        resto.append(f"a IA analisou {quantos} e não achou relação com o problema")
    if sem_analise:
        resto.append(f"sem análise: {', '.join(sem_analise)}")
    if sobraram:
        resto.append(f"mais {sobraram} da última hora, sem análise")
    if not suspeitos:
        return [f"*PRs:* {'; '.join(resto)}"] if resto else []
    return ["*PRs que podem ter relação:*", *(_parecer(pr, agora) for pr in suspeitos), *([f"• {'; '.join(resto)}"] if resto else [])]


def _parecer(pr, agora):
    marcas = f", entrou às {_desde(datetime.fromisoformat(pr['quando']), agora)}" if pr["quando"] else ""
    if pr["no_cluster"]:
        marcas += f", no cluster às {_desde(datetime.fromisoformat(pr['no_cluster']), agora)}"
    elif pr["no_ar"]:
        marcas += ", no ar"
    marcas += ", visto em parte" if pr["em_parte"] else ""
    motivo = f". {_limpo(pr['motivo'])}" if pr["motivo"] else ""
    return f"• {_com_link(pr['nome'])}{marcas}: {PARECER[pr['parecer']]}{motivo}"


def _com_link(nome):
    # O link é montado aqui: um que a IA escrevesse poderia levar a qualquer lugar.
    pr = PR.fullmatch(nome)
    return f"<https://github.com/fiap-hackathon-dclt/{pr[2]}/pull/{pr[1]}|{nome}>" if pr else nome


def _nao_viu(diagnostico):
    return [_limpo(item) for item in diagnostico["nao_consegui_ver"]] if diagnostico else []


def _ha_problema(fatos):
    agora, antes = fatos["servicos_agora"] or {}, fatos["servicos_antes"] or {}
    return (
        # Sem as métricas, ninguém pode dizer que está normal.
        fatos["servicos_agora"] is None
        or any(not _normal(medida, antes.get(servico)) for servico, medida in agora.items())
        or bool(_etapas_ruins(fatos))
        or bool(fatos["logs"] and fatos["logs"]["grupos"])
        or bool(fatos["pods"])
        or any(d["prontos"] < d["esperados"] for d in (fatos["deployments"] or {}).values())
        or bool(_recursos_ruins(fatos))
        or any(t["resultado"] != "success" for t in fatos["terraform"] or [])
    )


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
    if antes and medida["por_minuto"] < antes["por_minuto"] / 2:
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
    linhas = _etapas_ruins(fatos)
    if not linhas:
        return ["*Etapas:* nenhuma com falha ou mais lenta" + ("" if antes else ", sem medida de antes")]
    resto = [f"• e mais {len(linhas) - MAX_ETAPAS}"] if len(linhas) > MAX_ETAPAS else []
    return ["*Etapas que pedem atenção:*", *linhas[:MAX_ETAPAS], *resto]


def _etapas_ruins(fatos):
    agora, antes = fatos["etapas_agora"], fatos["etapas_antes"] or []
    if not agora:
        return []
    era = {_quem(e): e for e in antes}
    piores = sorted(agora, key=lambda e: (-e["falhas"], -e["p95_ms"]))
    ruins = [_etapa(e, era.get(_quem(e))) for e in piores if _ruim(e, era.get(_quem(e)))]
    parados, sumidas = _sumidas(agora, antes)
    # As sumidas por último: são muitas numa queda, e cortariam a falha que explica o motivo.
    return parados + ruins + sumidas


def _quem(etapa):
    return etapa["servico"], etapa["etapa"]


def _ruim(etapa, antes):
    # Sem o antes para comparar, vale o aviso de latência do Datadog (L1).
    return etapa["falhas"] or etapa["p95_ms"] > (max(100, 2 * antes["p95_ms"]) if antes else 250)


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


def _cluster(alerta, fatos, detalhar):
    partes = [
        f"{_curto(nome)} com {d['prontos']} de {d['esperados']} pods prontos"
        for nome, d in (fatos["deployments"] or {}).items()
        if nome == alerta.servico or d["prontos"] < d["esperados"]
    ]
    if fatos["pods"] is not None:
        partes += [f"{p['pod']}: {p['problema']}" for p in fatos["pods"]] or ["nenhum reinício"]
    eventos = fatos["eventos"] or []
    if eventos and not detalhar:
        partes.append(f"{_vezes(len(eventos), 'aviso')} do Kubernetes")
        eventos = []
    linhas = [f"*Cluster:* {', '.join(partes)}"] if partes else []
    return linhas + [f"• {e['vezes']}x {e['objeto']}: {e['motivo']}, {_limpo(e['texto'])}" for e in eventos]


def _bancos_e_filas(fatos):
    linhas = _recursos_ruins(fatos)
    if linhas:
        return ["*Bancos e filas que pedem atenção:*", *linhas]
    bancos, medidas = fatos["bancos"], fatos["medidas_aws"]
    if not bancos or not medidas or None in bancos.values() or any(v["agora"] is None for m in medidas.values() for v in m.values()):
        return []
    antigas = medidas[FILA_DE_FALHAS]["esperando"]["agora"]
    resto = f", com {_vezes(round(antigas), 'mensagem antiga', 'mensagens antigas')} na fila de falhas" if antigas else ""
    return [f"*Bancos e filas:* nenhum fora do normal{resto}"]


def _recursos_ruins(fatos):
    linhas = []
    for recurso in RECURSOS:
        # Sem estado, só as medidas falam: a falta dele sai em "não consegui ver".
        estado = (fatos["bancos"] or {}).get(recurso) or BANCO_NO_AR[0]
        vistas = {m: v for m, v in (fatos["medidas_aws"] or {}).get(recurso, {}).items() if v["pior"] is not None}
        if estado not in BANCO_NO_AR or any(_passou(recurso, m, v["pior"], v["antes"]) for m, v in vistas.items()):
            partes = [f"estado {estado}"] if estado not in BANCO_NO_AR else []
            linhas.append(f"• {recurso}: {', '.join(partes + [_na_frase(recurso, m, v) for m, v in vistas.items()])}")
    return linhas


def _passou(recurso, medida, valor, antes):
    if recurso == FILA_DE_FALHAS:
        # Ela não esvazia sozinha: só o que entrou de novo interessa a este alerta.
        return medida == "esperando" and valor > (antes or 0)
    return {
        "cpu_pct": valor >= 80,
        "conexoes": valor >= 60,
        "disco_livre_gb": valor < 2,
        # Uma doação sai da fila em menos de 1 s.
        "mais_antiga_min": valor > 1,
    }.get(medida, False)


def _na_frase(recurso, medida, valor):
    agora, antes, pior = valor["agora"], valor["antes"], valor["pior"]
    notas = []
    if agora is None:
        notas.append("sem medida agora")
    elif _passou(recurso, medida, pior, antes) and not _passou(recurso, medida, agora, antes):
        notas.append(f"chegou a {_n(pior)}")
    if antes is not None:
        notas.append(f"antes {_n(antes)}")
    return FRASES[medida].format(_n(pior if agora is None else agora)) + (f" ({', '.join(notas)})" if notas else "")


def _mudancas(fatos, agora, detalhar):
    por_fora, linhas = _na_aws(fatos, agora), _chegaram(fatos, agora)
    quantas, aws = len(por_fora) + len(linhas), fatos["mudancas_aws"]
    viu_tudo = None not in (fatos["mudancas"], fatos["terraform"], aws) and not aws["faltou"]
    # Vendo só uma parte, ela sai inteira: um resumo daria o resto como verificado.
    if quantas and (detalhar or not viu_tudo):
        linhas.sort()
        # Quem mexeu por fora do Terraform nunca é cortado: é o que ninguém mais registra.
        ficam = sorted(por_fora + linhas[-MAX_MUDANCAS:])
        resto = [f"• e mais {quantas - len(ficam)} fora desta lista"] if quantas > len(ficam) else []
        return [
            "*Mudanças, desde 1 h antes do alerta:*",
            *resto,
            *(f"• {_desde(datetime.fromisoformat(quando), agora)}, {texto}" for quando, texto in ficam),
        ]
    if not viu_tudo:
        return []
    ate = _desde(agora - ATRASO_DA_AWS, agora)
    if quantas:
        return [f"*Mudanças:* {_vezes(quantas, 'encontrada')}, nenhuma apontada como causa (AWS até {ate})"]
    return [f"*Mudanças:* nenhuma nos serviços, e nenhuma na AWS até {ate}"]


def _chegaram(fatos, agora):
    """O que chegou ao cluster, e a automação da AWS. Um merge no código só conta quando a versão é promovida."""
    mudancas, deployments = fatos["mudancas"] or [], fatos["deployments"] or {}
    titulos = {m["versao"]: m["titulo"] for m in mudancas if m["repositorio"] == "solidarytech-microservices"}
    no_ar = {nome: d["deploy"] for nome, d in deployments.items() if d["deploy"]}
    linhas, promovidas = [], set()
    ultima = dict(p.groups() for m in sorted(mudancas, key=lambda m: m["quando"]) if (p := PROMOCAO.match(m["titulo"])))
    for m in mudancas:
        if promocao := PROMOCAO.match(m["titulo"]):
            servico, versao = promocao.groups()
            promovidas.add((servico, versao))
            # O próprio auxiliar não mexe nas doações.
            if servico != "aiops-service":
                titulo = f": {_limpo(titulos[versao])}" if versao in titulos else ""
                # A promoção só muda o gitops: quem diz que a versão está no ar é o cluster.
                esta_no_ar = no_ar.get(servico, {}).get("versao") == versao
                chegou = _chegou(hora_do_deploy(servico, m["quando"], deployments, mudancas), agora) if esta_no_ar else ""
                atende = deployments.get(servico, {}).get("versao")
                # Só na última: uma versão antiga já deu lugar a outra, e isso é o normal.
                parada = ", não está atendendo usuário" if versao == ultima[servico] and atende not in (None, "", versao) else ""
                linhas.append((m["quando"], f"{servico}, versão {versao} promovida{chegou}{parada}{titulo}"))
        elif m["repositorio"] != "solidarytech-microservices":
            linhas.append((m["quando"], f"{m['repositorio']}: {_limpo(m['titulo'])}"))
    linhas += [(t["comecou"], f"Terraform, {_limpo(t['nome'])}: {_fim(t, agora)}") for t in fatos["terraform"] or []]
    grupos = (fatos["mudancas_aws"] or {"grupos": []})["grupos"]
    # Com a execução na lista, o Terraform já está na linha dele.
    linhas += [_grupo(g, agora) for g in grupos if DO_TERRAFORM.search(g["quem"]) and not fatos["terraform"]]
    # Na subida, o cluster cria discos, regras e DNS: numa linha só, para não empurrar a causa para fora da lista.
    if do_cluster := [g for g in grupos if DO_CLUSTER.search(g["quem"])]:
        servicos, falhas = ", ".join(sorted({g["servico"] for g in do_cluster})), sum(g["vezes"] for g in do_cluster if g["falhas"])
        vezes = _vezes(sum(g["vezes"] for g in do_cluster), "mudança")
        falharam = f", {falhas} com falha" if falhas else ""
        linhas.append((max(g["ate"] for g in do_cluster), f"AWS, controladores do cluster: {vezes} ({servicos}){falharam}"))
    # Sem promoção no período, também na subida: numa linha só.
    outros = [(d["quando"], nome, d["versao"]) for nome, d in no_ar.items() if (nome, d["versao"]) not in promovidas]
    if outros:
        nomes = ", ".join(f"{_curto(nome)} ({versao})" for _, nome, versao in sorted(outros))
        linhas.append((min(outros)[0], f"deploy de {nomes}"))
    return linhas


def _chegou(quando, agora):
    # Com outra mudança no meio, a versão está no ar com certeza, mas a hora do último deploy pode ser da outra.
    return f", no cluster às {_desde(datetime.fromisoformat(quando), agora)}" if quando else ", no ar"


def _na_aws(fatos, agora):
    return [_grupo(g, agora) for g in (fatos["mudancas_aws"] or {"grupos": []})["grupos"] if not de_automacao(g["quem"])]


def _grupo(grupo, agora):
    # O que apaga vem primeiro: no meio de mudanças pequenas, é o que derruba.
    acoes = sorted(grupo["acoes"].items(), key=lambda acao: not APAGA.match(acao[0]))
    feitas = [_acao(grupo, *acao) for acao in acoes[:MAX_ACOES]]
    if resto := sum(vezes for _, vezes in acoes[MAX_ACOES:]):
        feitas.append(f"e mais {resto}")
    comecou = f", desde {_desde(datetime.fromisoformat(grupo['de']), agora)}" if grupo["vezes"] > 1 else ""
    falhou = f", FALHOU: {', '.join(grupo['falhas'][:3])}" if grupo["falhas"] else ""
    return grupo["ate"], f"AWS, {grupo['servico']} {', '.join(feitas)}{comecou}, por {grupo['quem']}{falhou}"


def _acao(grupo, acao, vezes):
    recurso = next((m["recurso"] for m in grupo["ultimas"] if m["acao"] == acao), "")
    if vezes > 1:
        return f"{vezes} {acao}"
    return f"{acao} em {_limpo(recurso)}" if recurso else acao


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


def _vezes(quantas, nome, plural=""):
    return f"{quantas} {nome if quantas == 1 else plural or nome + 's'}"


def _n(valor):
    return f"{valor:g}".replace(".", ",")


def _tempo(ms):
    return f"{ms} ms" if ms < 1000 else f"{_n(round(ms / 1000, 1))} s"


def _hora(momento):
    return momento.astimezone(BRASILIA).strftime("%Hh%M")


def _desde(inicio, agora):
    dia = inicio.astimezone(BRASILIA)
    return _hora(inicio) + ("" if dia.date() == agora.astimezone(BRASILIA).date() else f" de {dia:%d/%m}")
