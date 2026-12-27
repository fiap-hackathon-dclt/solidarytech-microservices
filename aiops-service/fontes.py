import json
import math
import os
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

TEMPO_LIMITE = 10
LIMITE_DE_LINHAS = 1000
CREDENCIAL = "/var/run/secrets/kubernetes.io/serviceaccount"
LOGS_DE_ERRO = '{service_namespace="solidarytech"} | detected_level=~"(?i)error|critical|fatal"'


class FonteFora(Exception):
    """O texto vai para o Slack, em "não consegui ver"."""


def _buscar(url, cabecalhos=None, contexto=None):
    try:
        with urlopen(Request(url, headers=cabecalhos or {}), timeout=TEMPO_LIMITE, context=contexto) as resposta:
            return json.load(resposta)
    except HTTPError as erro:
        raise FonteFora(f"HTTP {erro.code}") from erro
    except (URLError, OSError) as erro:
        if isinstance(erro, TimeoutError) or isinstance(getattr(erro, "reason", None), TimeoutError):
            raise FonteFora(f"não respondeu em {TEMPO_LIMITE} s") from erro
        raise FonteFora("sem conexão") from erro
    except ValueError as erro:
        raise FonteFora("resposta inválida") from erro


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

    def erros_nos_logs(self, desde, ate):
        parametros = urlencode(
            {
                "query": LOGS_DE_ERRO,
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
                linhas.append((rotulos.get("service_name", "?"), ": ".join(p.strip() for p in partes if p)))
        return linhas

    def cluster(self, caminho):
        cabecalhos, contexto = {}, None
        if os.path.exists(f"{CREDENCIAL}/token"):
            with open(f"{CREDENCIAL}/token", encoding="utf-8") as arquivo:
                cabecalhos["Authorization"] = f"Bearer {arquivo.read().strip()}"
            contexto = ssl.create_default_context(cafile=f"{CREDENCIAL}/ca.crt")
        return _buscar(self._cluster + caminho, cabecalhos, contexto)["items"]
