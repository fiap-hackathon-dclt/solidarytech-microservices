import json
import logging
import time
from decimal import Decimal
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)

TENTATIVAS = 3
# O raciocínio também conta aqui.
MAX_TOKENS = 10_000
MILHAO = Decimal(1_000_000)


class IaFora(Exception):
    """O texto vai para o Slack, no lugar da hipótese."""


class SemTempo(IaFora):
    pass


class SemModelo:
    """Fica no lugar do Modelo com a IA desligada: a mensagem sai com os fatos e o motivo."""

    nome, tokens, gasto = "nenhum", 0, Decimal(0)

    def __init__(self, motivo):
        self._motivo = motivo

    def pedir(self, *_):
        raise IaFora(self._motivo)


class Modelo:
    def __init__(self, url, chave, nome, precos, esforco):
        self.nome = nome
        self.gasto = Decimal(0)
        self.tokens = 0
        self._url = f"{url}/responses"
        self._chave = chave
        self._precos = precos
        self._esforco = esforco

    def pedir(self, instrucoes, conversa, ferramentas, escolha, segundos):
        corpo = {
            "model": self.nome,
            "instructions": instrucoes,
            "input": conversa,
            "tools": ferramentas,
            "tool_choice": escolha,
            "reasoning": {"effort": self._esforco},
            "max_output_tokens": MAX_TOKENS,
            # A OpenAI não guarda a conversa para consulta (ADR 0103).
            "store": False,
        }
        resposta = self._enviar(json.dumps(corpo).encode(), time.monotonic() + segundos)
        self._somar(resposta.get("usage"))
        if resposta["status"] != "completed":
            detalhe = resposta.get("incomplete_details") or resposta.get("error") or {}
            raise IaFora(f"a resposta veio incompleta ({detalhe.get('reason') or detalhe.get('code') or '?'})")
        return resposta["output"]

    def _enviar(self, corpo, prazo):
        cabecalhos = {"Authorization": f"Bearer {self._chave}", "Content-Type": "application/json"}
        for tentativa in range(1, TENTATIVAS + 1):
            sobra = prazo - time.monotonic()
            if sobra <= 0:
                break
            try:
                with urlopen(Request(self._url, data=corpo, headers=cabecalhos), timeout=sobra) as resposta:
                    return json.load(resposta)
            except HTTPError as erro:
                motivo, insistir = _explicar(erro)
            except TimeoutError:
                log.warning("OpenAI não respondeu: o pedido pode ter sido cobrado, e não entra no gasto")
                break
            except (OSError, ValueError, HTTPException) as erro:
                motivo, insistir = f"sem resposta da OpenAI ({type(erro).__name__})", True
            log.warning("OpenAI, tentativa %s: %s", tentativa, motivo)
            if not insistir or tentativa == TENTATIVAS:
                # Sem o erro original: o texto dele pode trazer parte da chave.
                raise IaFora(motivo) from None
            time.sleep(min(2**tentativa, max(prazo - time.monotonic(), 0)))
        raise SemTempo("a OpenAI não respondeu a tempo")

    def _somar(self, uso):
        if not uso:
            log.error("A OpenAI não informou o uso: pedido não contado no gasto")
            return
        detalhes = uso.get("input_tokens_details") or {}
        lidos, gravados = detalhes.get("cached_tokens") or 0, detalhes.get("cache_write_tokens") or 0
        self.tokens += uso["input_tokens"] + uso["output_tokens"]
        self.gasto += (
            (uso["input_tokens"] - lidos - gravados) * self._precos["entrada"]
            + lidos * self._precos["cache"]
            + gravados * self._precos["gravacao"]
            + uso["output_tokens"] * self._precos["saida"]
        ) / MILHAO


def _explicar(erro):
    try:
        detalhe = json.load(erro)["error"]
        tipo, codigo = detalhe.get("type"), detalhe.get("code")
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        tipo = codigo = None
    if tipo == "insufficient_quota" or str(codigo).endswith(("balance_exhausted", "spend_limit_exceeded")):
        return "o crédito ou o limite de gasto da OpenAI acabou", False
    if erro.code == 401:
        return "a OpenAI recusou a chave", False
    return f"a OpenAI respondeu HTTP {erro.code} ({codigo or tipo or '?'})", erro.code == 429 or erro.code >= 500
