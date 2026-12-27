import json
import math
import os
import ssl
from datetime import UTC, datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from mascara import sem_segredo

TEMPO_LIMITE = 10
LIMITE_DE_LINHAS = 1000
# Na memória o JSON ocupa umas 8 vezes isto, e o pod tem 256 MiB.
MAX_BYTES = 10 * 2**20
CREDENCIAL = "/var/run/secrets/kubernetes.io/serviceaccount"
NAMESPACE = 'service_namespace="solidarytech"'
SO_ERROS = ' | detected_level=~"(?i)error|critical|fatal"'


class FonteFora(Exception):
    """O texto vai para o Slack, em "não consegui ver"."""


def _buscar(url, cabecalhos=None, contexto=None):
    try:
        with urlopen(Request(url, headers=cabecalhos or {}), timeout=TEMPO_LIMITE, context=contexto) as resposta:
            return _ler(resposta)
    except HTTPError as erro:
        raise FonteFora(f"HTTP {erro.code}{_motivo(erro)}") from erro
    except (URLError, OSError) as erro:
        if isinstance(erro, TimeoutError) or isinstance(getattr(erro, "reason", None), TimeoutError):
            raise FonteFora(f"não respondeu em {TEMPO_LIMITE} s") from erro
        raise FonteFora("sem conexão") from erro
    except ValueError as erro:
        raise FonteFora("resposta inválida") from erro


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
    def __init__(self, thanos, loki, cluster):
        self._thanos = thanos
        self._loki = loki
        self._cluster = cluster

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
