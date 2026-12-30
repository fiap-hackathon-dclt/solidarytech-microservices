import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC

from consultas import FERRAMENTAS, em_brasilia, ferramenta
from instrucoes import INSTRUCOES
from modelo import IaFora, SemTempo
from prs import citados, nome

log = logging.getLogger(__name__)

# Tempo guardado para ela escrever a conclusão.
RESERVA_S = 60
SEM_HIPOTESE = "sem_hipotese"
ALARME_FALSO = "alarme_falso"
CONFIANCAS = ["alta", "media", "baixa", SEM_HIPOTESE, ALARME_FALSO]
PODE_RECOMENDAR = ("alta", "media")
CAUSA, SEM_RELACAO, NAO_ANALISADO = "causa", "sem_relacao", "nao_analisado"
NAO_SEI = "nao_sei"
PARECERES = [CAUSA, SEM_RELACAO, NAO_SEI]
COMMIT = re.compile(r"\b[0-9a-f]{7,40}\b")
VOLTAR = re.compile(r"(?i)\brevert|\bvolt(?:ar|e)\b|\bdesf(?:az|aç)")
# Um comando ou link seria copiado no meio do incidente. "Esperar o terraform apply terminar" pode.
COMANDO = re.compile(
    r"(?i)https?://|\b(?:kubectl|curl|wget)\b|\bterraform\s+(?:destroy|import|taint|apply\s+-)"
    r"|\b(?:rode|rodar|execute|executar|use|usar)\W+(?:\w+\W+){0,3}terraform\s+apply\b"
    r"|\bhelm\s+(?:install|upgrade|rollback|uninstall)\b"
    r"|\baws\s+[\w-]+\s+(?:rm\b|(?:create|delete|modify|purge|put|reboot|remove|set|start|stop|terminate|update)-)"
    r"|\b(?:delete\s+from|(?:alter|drop|truncate)\s+table)\b"
)

TEXTO = {"type": "string"}
LISTA = {"type": "array", "items": TEXTO}
ENTREGA = ferramenta(
    "entregar_diagnostico",
    "Encerra a investigação e manda o diagnóstico ao analista.",
    prs={
        "type": "array",
        "description": "Um parecer para cada PR de prs.abertos, nos fatos. Nenhum pode faltar.",
        "items": {
            "type": "object",
            "properties": {
                "versao": TEXTO,
                "parecer": {"type": "string", "enum": PARECERES},
                "motivo": {**TEXTO, "description": "Por quê, em 1 frase curta."},
            },
            "required": ["versao", "parecer", "motivo"],
            "additionalProperties": False,
        },
    },
    confianca={"type": "string", "enum": CONFIANCAS},
    hipotese={
        **TEXTO,
        "description": "A causa mais provável, em até 2 frases. Sem hipótese, o que descartou e o que ainda falha. "
        "Num alarme falso, 1 frase.",
    },
    evidencias={**LISTA, "description": "Até 3, só as que sustentam a hipótese, cada uma com número e horário."},
    confirmar_antes={**TEXTO, "description": "O que uma pessoa olha antes de agir, em 1 frase. Só leitura."},
    reverter={**TEXTO, "description": "A versao do PR que causou a falha, se reverter resolve. Senão, vazio."},
    recomendacao={**TEXTO, "description": "O que fazer agora para a falha parar, e o risco disso, em até 2 frases."},
    correcao={**TEXTO, "description": "O que corrigir depois, com calma: o arquivo, o trecho e como. Até 2 frases, ou vazio."},
    nao_consegui_ver={**LISTA, "description": "Até 2, em poucas palavras: só o que poderia mudar a conclusão. Vazio se nada fez falta."},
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
    esgotou, entregue = False, None
    while True:
        sobra = prazo - time.monotonic()
        ultima = esgotou or len(passos) >= maximo or sobra <= RESERVA_S
        escolha = {"type": "function", "name": ENTREGA["name"]} if ultima else "required"
        espera = sobra if ultima else sobra - RESERVA_S
        try:
            saida = modelo.pedir(INSTRUCOES, conversa, [*FERRAMENTAS, ENTREGA], escolha, espera)
        except IaFora as erro:
            # Ela só voltou para completar os pareceres: vale o que já tinha entregado.
            if entregue:
                return _conferir(entregue, fatos, passos)
            if ultima or not isinstance(erro, SemTempo):
                raise
            # A reserva continua inteira: ela conclui com o que já viu.
            esgotou = True
            continue
        pedidos = [item for item in saida if item["type"] == "function_call"]
        entrega = next((pedido for pedido in pedidos if pedido["name"] == ENTREGA["name"]), None)
        if entrega:
            if entregue:
                return _completar(entregue, entrega["arguments"], fatos, passos)
            entregue = json.loads(entrega["arguments"])
            # Do que o código não conseguiu abrir não se cobra parecer.
            faltam = [pr["versao"] for pr in _pareceres(entregue, fatos) if pr["parecer"] == NAO_ANALISADO and not pr["falha"]]
            if ultima or not faltam:
                return _conferir(entregue, fatos, passos)
        elif ultima or not pedidos:
            if entregue:
                return _conferir(entregue, fatos, passos)
            raise IaFora("a IA parou sem entregar o diagnóstico")
        # Tudo volta, inclusive o raciocínio: com store=False, a OpenAI não lembra de nada.
        conversa += saida
        for pedido in pedidos:
            if pedido is entrega:
                resposta = f"Faltou o parecer de {', '.join(faltam)}. Entregue de novo, completo, com um parecer para cada PR."
            else:
                resposta = _consultar(pedido, consultas, passos, maximo, prazo)
            conversa.append({"type": "function_call_output", "call_id": pedido["call_id"], "output": resposta})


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
    # Um nome com </dados> fecharia o bloco antes da hora, e o resto dele pareceria instrução.
    texto = json.dumps(dados, ensure_ascii=False).replace("<", "\\u003c")
    return em_brasilia(f"Investigue este alerta.\n<dados>\n{texto}\n</dados>")


def _completar(antes, argumentos, fatos, passos):
    """Na volta, ela pode mandar só o que faltava ou mudar de ideia depois de ler o PR esquecido."""
    try:
        depois = json.loads(argumentos)
        vistos = {parecer["versao"][:7] for parecer in depois["prs"]}
        completa = depois["hipotese"].strip() and (depois["evidencias"] or not antes["evidencias"])
        pareceres = [*depois["prs"], *(parecer for parecer in antes["prs"] if parecer["versao"][:7] not in vistos)]
        return _conferir({**(depois if completa else antes), "prs": pareceres}, fatos, passos)
    except (IaFora, AttributeError, KeyError, TypeError, ValueError):
        log.warning("A segunda entrega veio quebrada: vale a primeira")
        return _conferir(antes, fatos, passos)


def _pareceres(diagnostico, fatos):
    dados = {parecer["versao"][:7]: parecer for parecer in diagnostico["prs"]}
    pareceres = []
    for pr in fatos["prs"]["abertos"]:
        dado = dados.get(pr["versao"])
        # O que o código não conseguiu abrir ela também não viu.
        valido = dado and not pr["falha"] and dado["parecer"] in PARECERES
        motivo = dado["motivo"][:200] if valido else pr["falha"]
        pareceres.append(
            {
                "versao": pr["versao"],
                "nome": nome(pr),
                "quando": pr["quando"],
                "no_ar": pr["no_ar"],
                "no_cluster": pr["no_cluster"],
                "em_parte": pr["em_parte"],
                "falha": pr["falha"],
                "parecer": dado["parecer"] if valido else NAO_ANALISADO,
                "motivo": "" if COMANDO.search(motivo) else motivo,
            }
        )
    return pareceres


def _recusa(diagnostico, pareceres, fatos, passos):
    """Por que a recomendação não pode sair, se houver motivo."""
    texto = f"{diagnostico['recomendacao']}\n{diagnostico['correcao']}"
    if comando := COMANDO.search(texto):
        return f"tinha comando ou link: {comando[0]}"
    vistos = [m["titulo"] for m in [*(fatos["mudancas"] or []), *fatos["prs"]["abertos"]]]
    # Um PR que ela mesma abriu também é um fato. A primeira linha é o título dele.
    vistos += [p["resposta"].partition("\n")[0] for p in passos if p["pergunta"].startswith("ver_mudanca ")]
    if inventados := citados(texto) - citados(" ".join(vistos)):
        return f"cita PR que não está nos fatos: {', '.join(sorted(inventados))}"
    culpados = [pr for pr in pareceres if pr["parecer"] == CAUSA]
    reverter = {_versao(diagnostico["reverter"])} - {""} or citados(diagnostico["reverter"])
    if sobra := reverter - {pr["versao"] for pr in culpados}:
        return f"manda reverter {', '.join(sorted(sobra))}, que ela não apontou como causa"
    frases = " ".join(frase for frase in re.split(r"(?<=[.;!?])\s+|\n", texto) if VOLTAR.search(frase))
    if sobra := citados(frases) - citados(" ".join(pr["nome"] for pr in culpados)):
        return f"fala em reverter o PR {', '.join(sorted(sobra))}, que ela não apontou como causa"
    return ""


def _versao(texto):
    # Ela pode escrever "vazio" ou "nenhum" em vez de deixar o campo em branco.
    achada = COMMIT.search(texto)
    return achada[0][:7] if achada else ""


def _conferir(diagnostico, fatos, passos):
    textos = [diagnostico[campo] for campo in ("hipotese", "confirmar_antes", "reverter", "recomendacao", "correcao")]
    textos += [*diagnostico["evidencias"], *diagnostico["nao_consegui_ver"]]
    if diagnostico["confianca"] not in CONFIANCAS or not all(isinstance(texto, str) for texto in textos):
        raise IaFora("a IA devolveu um diagnóstico fora do formato")
    evidencias = [e for e in diagnostico["evidencias"] if e.strip()][:3]
    # Hipótese sem evidência não passa como hipótese, diga ela o que disser.
    confianca = diagnostico["confianca"] if evidencias or diagnostico["confianca"] == ALARME_FALSO else SEM_HIPOTESE
    confirmar, pareceres = diagnostico["confirmar_antes"].strip(), _pareceres(diagnostico, fatos)
    # Com pouca confiança, uma solução bem escrita levaria a pessoa ao erro.
    recomenda = confianca in PODE_RECOMENDAR and bool(confirmar)
    if recomenda and (motivo := _recusa(diagnostico, pareceres, fatos, passos)):
        log.warning("Recomendação descartada, %s", motivo)
        recomenda = False
    if confianca in (SEM_HIPOTESE, ALARME_FALSO):
        # "Não achei a causa" e "PR #1: causa" se contradizem.
        pareceres = [{**pr, "parecer": NAO_SEI} if pr["parecer"] == CAUSA else pr for pr in pareceres]
    revertido = _versao(diagnostico["reverter"])
    return {
        "confianca": confianca,
        "hipotese": diagnostico["hipotese"][:600],
        "evidencias": [e[:300] for e in evidencias],
        "confirmar_antes": confirmar[:600],
        "prs": pareceres,
        # O nome sai dos fatos, e não do texto da IA.
        "reverter": next((pr["nome"] for pr in pareceres if pr["versao"] == revertido), "") if recomenda else "",
        "recomendacao": diagnostico["recomendacao"].strip()[:600] if recomenda else "",
        "correcao": diagnostico["correcao"].strip()[:600] if recomenda else "",
        "nao_consegui_ver": [n[:200] for n in diagnostico["nao_consegui_ver"] if n.strip()][:2],
    }
