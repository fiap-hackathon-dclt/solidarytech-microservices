import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC

from consultas import FERRAMENTAS, em_brasilia, ferramenta
from instrucoes import INSTRUCOES
from modelo import IaFora, SemTempo

log = logging.getLogger(__name__)

# Tempo guardado para ela escrever a conclusão.
RESERVA_S = 60
SEM_HIPOTESE = "sem_hipotese"
CONFIANCAS = ["alta", "media", "baixa", SEM_HIPOTESE]

TEXTO = {"type": "string"}
LISTA = {"type": "array", "items": TEXTO}
ENTREGA = ferramenta(
    "entregar_diagnostico",
    "Encerra a investigação e manda o diagnóstico ao analista.",
    confianca={"type": "string", "enum": CONFIANCAS},
    hipotese={**TEXTO, "description": "A causa mais provável, em até 2 frases. Sem hipótese, o que foi descartado."},
    evidencias={**LISTA, "description": "Até 4, cada uma com número e horário."},
    o_que_fazer={**TEXTO, "description": "O próximo passo para uma pessoa, em até 2 frases."},
    nao_consegui_ver={**LISTA, "description": "O que faltou consultar. Vazio se nada fez falta."},
)


@dataclass
class Investigacao:
    diagnostico: dict | None = None
    falha: str = ""
    passos: list = field(default_factory=list)


def investigar(alerta, fatos, consultas, modelo, prazo, maximo):
    """Nunca levanta erro: sem hipótese, os fatos ainda precisam chegar ao Slack."""
    feita = Investigacao()
    try:
        feita.diagnostico = _conversar(alerta, fatos, consultas, modelo, prazo, maximo, feita.passos)
    except IaFora as erro:
        feita.falha = str(erro)
    except Exception:
        log.exception("Investigação interrompida")
        feita.falha = "erro inesperado na investigação"
    return feita


def _conversar(alerta, fatos, consultas, modelo, prazo, maximo, passos):
    conversa = [{"role": "user", "content": _comeco(alerta, fatos)}]
    esgotou = False
    while True:
        sobra = prazo - time.monotonic()
        ultima = esgotou or len(passos) >= maximo or sobra <= RESERVA_S
        escolha = {"type": "function", "name": ENTREGA["name"]} if ultima else "required"
        espera = sobra if ultima else sobra - RESERVA_S
        try:
            saida = modelo.pedir(INSTRUCOES, conversa, [*FERRAMENTAS, ENTREGA], escolha, espera)
        except SemTempo:
            if ultima:
                raise
            # A reserva continua inteira: ela conclui com o que já viu.
            esgotou = True
            continue
        pedidos = [item for item in saida if item["type"] == "function_call"]
        for pedido in pedidos:
            if pedido["name"] == ENTREGA["name"]:
                return _conferir(json.loads(pedido["arguments"]))
        if ultima or not pedidos:
            raise IaFora("a IA parou sem entregar o diagnóstico")
        # Tudo volta, inclusive o raciocínio: com store=False, a OpenAI não lembra de nada.
        conversa += saida
        for pedido in pedidos:
            conversa.append(
                {
                    "type": "function_call_output",
                    "call_id": pedido["call_id"],
                    "output": _consultar(pedido, consultas, passos, maximo, prazo),
                }
            )


def _consultar(pedido, consultas, passos, maximo, prazo):
    # Ela pode pedir várias de uma vez: os limites valem para cada uma.
    if len(passos) >= maximo or prazo - time.monotonic() <= RESERVA_S:
        return "Limite de consultas ou de tempo atingido. Entregue o diagnóstico."
    comeco = time.monotonic()
    fonte, texto, falha = consultas.fazer(pedido["name"], pedido["arguments"])
    passos.append(
        {
            "pergunta": f"{pedido['name']} {pedido['arguments']}"[:1000],
            "fonte": fonte,
            "resposta": texto,
            "falha": falha,
            "duracao_ms": round((time.monotonic() - comeco) * 1000),
        }
    )
    log.info("Consulta %s, %s: %s", len(passos), pedido["name"], falha or "ok")
    return f"{f'FALHOU: {falha}' if falha else texto}\n[restam {maximo - len(passos)} consultas]"


def _comeco(alerta, fatos):
    dados = {
        "alerta": {
            "titulo": alerta.titulo,
            "severidade": alerta.severidade,
            "servico": alerta.servico,
            "inicio": alerta.inicio.astimezone(UTC).isoformat(),
        },
        "fatos": {p["pergunta"]: p["resposta"] if not p["falha"] else f"falhou: {p['falha']}" for p in fatos["passos"]},
    }
    return em_brasilia(f"Investigue este alerta.\n<dados>\n{json.dumps(dados, ensure_ascii=False)}\n</dados>")


def _conferir(diagnostico):
    if diagnostico["confianca"] not in CONFIANCAS:
        raise IaFora("a IA devolveu um diagnóstico fora do formato")
    evidencias = [e for e in diagnostico["evidencias"] if e.strip()][:4]
    # Hipótese sem evidência não passa como hipótese, diga ela o que disser.
    confianca = diagnostico["confianca"] if evidencias else SEM_HIPOTESE
    return {
        "confianca": confianca,
        "hipotese": diagnostico["hipotese"][:600],
        "evidencias": [e[:300] for e in evidencias],
        "o_que_fazer": diagnostico["o_que_fazer"][:600],
        "nao_consegui_ver": [n[:200] for n in diagnostico["nao_consegui_ver"] if n.strip()][:4],
    }
