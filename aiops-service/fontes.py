import json
import math
import os
import re
import ssl
from datetime import UTC, datetime, timedelta
from functools import partial
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from mascara import sem_segredo
from prazo import com_prazo

TEMPO_LIMITE = 10
LIMITE_DE_LINHAS = 1000
# Na memória o JSON ocupa umas 8 vezes isto, e o pod tem 256 MiB.
MAX_BYTES = 10 * 2**20
CREDENCIAL = "/var/run/secrets/kubernetes.io/serviceaccount"
NAMESPACE = 'service_namespace="solidarytech"'
SO_ERROS = ' | detected_level=~"(?i)error|critical|fatal"'
# Um pedido pode começar antes do período e terminar depois dele, na fila.
FOLGA = timedelta(minutes=30)
MAX_TRACES = 3
MAX_ETAPAS = 200
REPOSITORIOS = ("solidarytech-gitops", "solidarytech-iac", "solidarytech-microservices")
CABECALHOS_GITHUB = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
UM_DIA = timedelta(days=1)


class FonteFora(Exception):
    """O texto vai para o Slack, em "não consegui ver"."""


def _buscar(url, cabecalhos=None, contexto=None, corpo=None):
    try:
        pedido = Request(url, corpo, cabecalhos or {})
        with urlopen(pedido, timeout=TEMPO_LIMITE, context=contexto) as resposta:
            return _ler(resposta)
    except HTTPError as erro:
        raise FonteFora(f"HTTP {erro.code}{_motivo(erro)}") from erro
    except (URLError, OSError) as erro:
        if isinstance(erro, TimeoutError) or isinstance(getattr(erro, "reason", None), TimeoutError):
            raise FonteFora(f"não respondeu em {TEMPO_LIMITE} s") from erro
        raise FonteFora("sem conexão") from erro
    except ValueError as erro:
        raise FonteFora("resposta inválida") from erro


def _buscar_fora(url, cabecalhos, corpo=None):
    # Fora do cluster, a resposta pode vir a conta-gotas, e o limite do urlopen não a segura.
    try:
        return com_prazo(TEMPO_LIMITE, partial(_buscar, url, cabecalhos, corpo=corpo))
    except TimeoutError as erro:
        raise FonteFora(f"não respondeu em {TEMPO_LIMITE} s") from erro


def _ler(resposta):
    corpo = resposta.read(MAX_BYTES + 1)
    if len(corpo) > MAX_BYTES:
        raise FonteFora(f"resposta acima de {MAX_BYTES // 2**20} MB")
    # Aqui, antes de qualquer corte: um segredo partido ao meio não seria reconhecido.
    return sem_segredo(json.loads(corpo))


def _motivo(erro):
    # O Thanos diz o que está errado na consulta, e com isso a IA corrige a próxima.
    try:
        return ": " + _ler(erro)["error"][:300]
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        return ""


class Fontes:
    def __init__(self, thanos, loki, cluster, datadog, chaves, github, aws=None):
        self._thanos = thanos
        self._loki = loki
        self._cluster = cluster
        self._datadog = datadog
        self._chaves = chaves
        self._github = github
        self.aws = aws

    def metricas(self, consulta, instante):
        parametros = urlencode({"query": consulta, "time": instante.timestamp()})
        dados = _buscar(f"{self._thanos}/api/v1/query?{parametros}")
        valores = {}
        for serie in dados["data"]["result"]:
            valor = float(serie["value"][1])
            if math.isfinite(valor):
                valores[serie["metric"]["exported_job"].removeprefix("solidarytech/")] = valor
        return valores

    def series(self, consulta, desde, ate, passo_s):
        periodo = {"start": desde.timestamp(), "end": ate.timestamp(), "step": passo_s}
        dados = _buscar(f"{self._thanos}/api/v1/query_range?{urlencode({'query': consulta, **periodo})}")
        return [(serie["metric"], serie["values"]) for serie in dados["data"]["result"]]

    def logs(self, desde, ate, servico="", so_erros=True):
        filtro = f'{{{NAMESPACE}, service_name="{servico}"}}' if servico else f"{{{NAMESPACE}}}"
        parametros = urlencode(
            {
                "query": filtro + (SO_ERROS if so_erros else ""),
                "start": int(desde.timestamp()) * 10**9,
                "end": int(ate.timestamp()) * 10**9,
                "limit": LIMITE_DE_LINHAS,
            }
        )
        dados = _buscar(f"{self._loki}/loki/api/v1/query_range?{parametros}")
        linhas = []
        for grupo in dados["data"]["result"]:
            rotulos = grupo["stream"]
            for valor in grupo["values"]:
                partes = (valor[1], rotulos.get("exception_message"))
                texto = ": ".join(p.strip() for p in partes if p)
                quando = datetime.fromtimestamp(int(valor[0]) // 10**9, UTC)
                linhas.append((rotulos.get("service_name", "?"), texto, quando))
        return linhas

    def cluster(self, caminho):
        cabecalhos, contexto = {}, None
        if os.path.exists(f"{CREDENCIAL}/token"):
            with open(f"{CREDENCIAL}/token", encoding="utf-8") as arquivo:
                cabecalhos["Authorization"] = f"Bearer {arquivo.read().strip()}"
            contexto = ssl.create_default_context(cafile=f"{CREDENCIAL}/ca.crt")
        return _buscar(self._cluster + caminho, cabecalhos, contexto)["items"]

    def etapas(self, servicos, desde, ate):
        filtro = f"service:({' OR '.join(servicos)})"
        grupos = [{"facet": "service", "limit": 10}, {"facet": "resource_name", "limit": 20}]
        medidas = [{"aggregation": "count"}, {"aggregation": "pc95", "metric": "@duration"}]
        falhas = {
            _quem(grupo): int(grupo["compute"]["c0"])
            for grupo in self._agregar(f"{filtro} status:error", desde, ate, medidas[:1], grupos)
        }
        return [
            {
                "servico": grupo["by"]["service"],
                "etapa": grupo["by"]["resource_name"],
                "guardadas": int(grupo["compute"]["c0"]),
                "falhas": falhas.get(_quem(grupo), 0),
                "p95_ms": _ms(grupo["compute"]["c1"]),
            }
            for grupo in self._agregar(filtro, desde, ate, medidas, grupos)
        ]

    def traces(self, servico, desde, ate, so_erros):
        # A entrada do serviço: um pedido pela rede, ou uma mensagem da fila.
        filtro = f"service:{servico} " + ("status:error" if so_erros else "@span.kind:(server OR consumer)")
        maior = {"aggregation": "max", "metric": "@duration"}
        lentos = {"facet": "trace_id", "limit": MAX_TRACES, "sort": {"type": "measure", "order": "desc", **maior}}
        ids = [grupo["by"]["trace_id"] for grupo in self._agregar(filtro, desde, ate, [maior], [lentos])]
        if not ids:
            return {}
        achados = self._spans(
            "events/search",
            "search_request",
            {
                "filter": _filtro(f"trace_id:({' OR '.join(ids)})", desde - FOLGA, ate + FOLGA),
                "sort": "timestamp",
                "page": {"limit": MAX_ETAPAS},
            },
        )
        por_trace = {id: [] for id in ids}
        for achado in achados:
            por_trace[achado["attributes"]["trace_id"]].append(_etapa(achado["attributes"]))
        return por_trace

    def _agregar(self, filtro, desde, ate, medidas, grupos):
        # Sem o env, viriam também os pedidos do k6 na cópia de teste.
        pedido = {"filter": _filtro(f"env:prod {filtro}", desde, ate), "compute": medidas, "group_by": grupos}
        return [grupo["attributes"] for grupo in self._spans("analytics/aggregate", "aggregate_request", pedido)]

    def _spans(self, caminho, tipo, atributos):
        corpo = json.dumps({"data": {"type": tipo, "attributes": atributos}}).encode()
        cabecalhos = {"Content-Type": "application/json", **self._chaves}
        return _buscar_fora(f"{self._datadog}/api/v2/spans/{caminho}", cabecalhos, corpo)["data"]

    def mudancas(self, desde):
        achadas = []
        for repositorio in REPOSITORIOS:
            commits = self._no_github(f"{repositorio}/commits", sha="main", since=_utc(desde), per_page=100)
            por_versao = {commit["sha"]: commit for commit in commits}
            # De pai em pai, a partir do mais novo: os commits de dentro de um PR ficam de fora.
            versao = commits[0]["sha"] if commits else ""
            while versao in por_versao:
                commit = por_versao[versao]
                achadas.append({"repositorio": repositorio, **_mudanca(commit)})
                versao = commit["parents"][0]["sha"] if commit["parents"] else ""
        return sorted(achadas, key=lambda mudanca: mudanca["quando"])

    def terraform(self, desde):
        # Desde a véspera: refazer uma execução antiga muda a hora do fim, e não a da criação.
        filtro = {"created": f">={_utc(desde - UM_DIA)}", "per_page": 100, "exclude_pull_requests": "true"}
        execucoes = self._no_github("solidarytech-iac/actions/runs", **filtro)["workflow_runs"]
        return [
            {
                "nome": (execucao["name"] or execucao["path"]) + (" (agendado)" if execucao["event"] == "schedule" else ""),
                "versao": execucao["head_sha"][:7],
                "comecou": execucao["run_started_at"],
                "terminou": execucao["updated_at"] if execucao["conclusion"] else None,
                "resultado": execucao["conclusion"] or execucao["status"],
            }
            for execucao in reversed(execucoes)
            # Num PR só roda o plan, que não muda nada.
            if execucao["event"] != "pull_request"
            # O destroy agendado que chega de dia termina bem sem derrubar nada (desafio 0021).
            and (execucao["event"], execucao["conclusion"]) != ("schedule", "success")
            and (not execucao["conclusion"] or execucao["updated_at"] >= _utc(desde))
        ]

    def mudanca(self, repositorio, versao):
        # O GitHub entrega também o commit de um PR que qualquer pessoa abriu: só vale o que está na main.
        if self._no_github(f"{repositorio}/compare/main...{versao}")["ahead_by"] != 0:
            raise FonteFora("esta versão não está na main")
        return self.abrir(repositorio, versao)

    def abrir(self, repositorio, versao):
        """Sem conferir a main: só para a versão que veio da lista de mudanças ou do cluster."""
        commit = self._no_github(f"{repositorio}/commits/{versao}")
        arquivos = [
            {"nome": a["filename"], "mais": a["additions"], "menos": a["deletions"], "diff": a.get("patch", "")}
            for a in commit["files"]
        ]
        return {**_mudanca(commit), "arquivos": arquivos}

    def _no_github(self, caminho, **parametros):
        try:
            return _buscar_fora(f"{self._github}/{caminho}?{urlencode(parametros)}", CABECALHOS_GITHUB)
        except FonteFora as erro:
            recusa = erro.__cause__
            if isinstance(recusa, HTTPError) and recusa.headers.get("x-ratelimit-remaining") == "0":
                raise FonteFora("acabaram os pedidos desta hora, 60 sem senha") from erro
            raise


def _quem(grupo):
    return grupo["by"]["service"], grupo["by"]["resource_name"]


def _filtro(consulta, desde, ate):
    return {"query": consulta, "from": desde.isoformat(), "to": ate.isoformat()}


# Só os campos listados saem: a etapa inteira traria o IP e a cidade de quem chamou.
def _etapa(atributos):
    extras = atributos.get("custom", {})
    erro = extras.get("error", {})
    motivos = (extras.get("http", {}).get("status_code"), erro.get("type"), erro.get("message"))
    return {
        "id": atributos["span_id"],
        "pai": atributos["parent_id"],
        "servico": atributos["service"],
        "etapa": atributos["resource_name"],
        "inicio": datetime.fromisoformat(atributos["start_timestamp"]),
        "ms": _ms(extras["duration"]),
        "falhou": atributos["status"] == "error",
        # O código HTTP costuma vir repetido, como tipo do erro.
        "motivo": " ".join(dict.fromkeys(str(m) for m in motivos if m)),
    }


# Só os campos listados saem: o commit inteiro traria o e-mail de quem o fez.
def _mudanca(commit):
    linhas = [linha for linha in commit["commit"]["message"].splitlines() if linha.strip()]
    pr = re.match(r"Merge pull request (#\d+)", linhas[0])
    # Num merge, o título do PR é a segunda linha.
    do_pr = pr and len(linhas) > 1
    titulo = re.sub(r"\b([0-9a-f]{7})[0-9a-f]{33}\b", r"\1", linhas[1] if do_pr else linhas[0])[:200]
    return {
        "versao": commit["sha"][:7],
        "quando": commit["commit"]["committer"]["date"],
        "titulo": f"{titulo} (PR {pr[1]})" if do_pr else titulo,
    }


def _utc(momento):
    return momento.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ms(nanossegundos):
    return round(nanossegundos / 10**6, 1)
