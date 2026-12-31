import json
import logging
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from aws import RECURSOS
from fontes import LIMITE_DE_LINHAS, MAX_ETAPAS, REPOSITORIOS, FonteFora
from memoria import BRASILIA
from perguntas import (
    DEPLOYMENTS,
    PODS,
    ROLLOUTS,
    SERVICOS,
    agrupar,
    peso_da_nova,
    situacao,
)
from prs import cortar, em_texto

log = logging.getLogger(__name__)

MAX_SERIES = 20
PONTOS = 12
MAX_MOTIVO = 500
UM_DIA = 24 * 60
COMMIT = re.compile(r"[0-9a-f]{7,40}")
EVENTO = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
EM_UTC = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)")
# Iguais em todas as séries, ou códigos longos que o pod já identifica.
RUIDO = {"cluster", "tenant_id", "prometheus", "endpoint", "id", "uid", "metrics_path"}
SELETOR = re.compile(r"(?<![\w:])([\w:]*)\s*\{([^}=~]*[=~][^}]*)\}")
ALVO = re.compile(
    r"""\b(?:(?:namespace|__name__)\s*=~?\s*["'`]solidarytech[\w:]*(?:\.[*+])?|__name__\s*=\s*["'`][\w:]+)["'`]"""
)
# Palavras do PromQL que vêm antes de um seletor e não são nome de métrica.
PALAVRAS = {"", "or", "and", "unless", "atan2", "bool", "group_left", "group_right"}


def ferramenta(nome, descricao, /, **campos):
    return {
        "type": "function",
        "name": nome,
        "description": descricao,
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": campos,
            "required": list(campos),
            "additionalProperties": False,
        },
    }


INICIO = {"type": "integer", "description": "Quantos minutos atrás o período começa."}
FIM = {"type": "integer", "description": "Quantos minutos atrás ele termina. 0 é agora."}

FERRAMENTAS = [
    ferramenta(
        "consultar_metricas",
        "Executa uma consulta PromQL no Thanos. Agregue com sum by ou topk: só as primeiras séries voltam. "
        'Escreva o nome da métrica. Sem ele, só com namespace="solidarytech".',
        consulta={"type": "string", "description": "A consulta em PromQL."},
        inicio_min={**INICIO, "description": INICIO["description"] + " Vai até agora. Use 0 para só o valor de agora."},
    ),
    ferramenta(
        "buscar_logs",
        "Lê os logs de um serviço, com as linhas repetidas agrupadas.",
        servico={"type": "string", "enum": list(SERVICOS)},
        inicio_min=INICIO,
        fim_min={
            **FIM,
            "description": FIM["description"] + " Só voltam as linhas mais novas do período: "
            "para ver o começo do incidente, termine logo depois dele.",
        },
        contem={"type": "string", "description": "Só linhas com este texto. Vazio traz todas."},
        so_erros={"type": "boolean"},
    ),
    ferramenta(
        "buscar_traces",
        "Mostra os 3 pedidos mais lentos que passaram por um serviço, etapa por etapa, em todos os serviços.",
        servico={"type": "string", "enum": list(SERVICOS)},
        inicio_min=INICIO,
        fim_min=FIM,
        so_erros={"type": "boolean", "description": "Só os pedidos em que este serviço falhou."},
    ),
    ferramenta(
        "ver_cluster",
        "Lista o estado dos deployments, dos pods ou os eventos do namespace dos serviços.",
        tipo={"type": "string", "enum": ["deployments", "pods", "eventos"]},
        nome={"type": "string", "description": "Começo do nome do objeto. Vazio traz todos."},
    ),
    ferramenta(
        "ver_mudanca",
        "Abre uma mudança que entrou na main: os arquivos e as linhas alteradas.",
        repositorio={"type": "string", "enum": list(REPOSITORIOS)},
        versao={"type": "string", "description": "O código do commit, de 7 a 40 letras e números."},
        arquivo={"type": "string", "description": "Só arquivos com este texto no caminho. Vazio traz todos."},
    ),
    ferramenta(
        "ver_mudanca_aws",
        "Abre uma mudança feita na AWS e mostra o que foi pedido, como a permissão que entrou.",
        id={"type": "string", "description": "O id da mudança, como está nos fatos."},
    ),
    ferramenta(
        "ver_banco_ou_fila",
        "Mostra a evolução de um banco (CPU, conexões, disco e memória) ou de uma fila (mensagens esperando e a "
        "idade da mais antiga, em minutos).",
        recurso={"type": "string", "enum": list(RECURSOS)},
        inicio_min=INICIO,
        fim_min=FIM,
    ),
]


class Consultas:
    def __init__(self, fontes, agora):
        self._fontes = fontes
        self._agora = agora
        # Só o que está aqui pode ser chamado, seja qual for o nome que a IA mandar.
        self._permitidas = {
            "consultar_metricas": ("Thanos", self._metricas),
            "buscar_logs": ("Loki", self._logs),
            "buscar_traces": ("Datadog", self._traces),
            "ver_cluster": ("cluster", self._cluster),
            "ver_mudanca": ("GitHub", self._mudanca),
            "ver_mudanca_aws": ("AWS", self._mudanca_aws),
            "ver_banco_ou_fila": ("AWS", self._banco_ou_fila),
        }

    def fazer(self, nome, argumentos):
        """Devolve a fonte, o texto para a IA e a falha, se houve."""
        if nome not in self._permitidas:
            return "nenhuma", "", f"a consulta {nome} não existe"
        fonte, consultar = self._permitidas[nome]
        try:
            return fonte, cortar(em_brasilia(consultar(**json.loads(argumentos)))), ""
        except FonteFora as erro:
            return fonte, "", str(erro)
        except (TypeError, ValueError) as erro:
            return fonte, "", f"pedido inválido: {erro}"[:300]
        except Exception:
            log.exception("Resposta inesperada: %s", fonte)
            return fonte, "", "resposta inesperada"

    def _atras(self, minutos, maximo=30 * UM_DIA):
        return self._agora - timedelta(minutes=min(max(int(minutos), 0), maximo))

    def _metricas(self, consulta, inicio_min):
        _exigir_alvo(consulta)
        desde = self._atras(inicio_min)
        periodo = (self._agora - desde).total_seconds()
        series = self._fontes.series(consulta, desde, self._agora, max(60, round(periodo / PONTOS)))
        if not series:
            return "Nenhuma série. Confira o nome e os rótulos: pode não existir, ou não ter dado no período."
        linhas = [f"{_rotulos(metrica)} {_pontos(valores)}" for metrica, valores in series[:MAX_SERIES]]
        if len(series) > MAX_SERIES:
            linhas.insert(0, f"[cortado: {MAX_SERIES} de {len(series)} séries. Agregue com sum by ou topk]")
        return "\n".join(linhas)

    def _periodo(self, servico, inicio_min, fim_min):
        if servico not in SERVICOS:
            raise ValueError(f"serviço {servico} não existe")
        return self._intervalo(inicio_min, fim_min)

    def _intervalo(self, inicio_min, fim_min):
        desde, ate = self._atras(inicio_min, UM_DIA), self._atras(fim_min, UM_DIA)
        if desde >= ate:
            raise ValueError(f"inicio_min precisa ser maior que fim_min, e o mais antigo é {UM_DIA}")
        return desde, ate

    def _logs(self, servico, inicio_min, fim_min, contem, so_erros):
        desde, ate = self._periodo(servico, inicio_min, fim_min)
        # A palavra é procurada aqui, e não na consulta: assim a IA não escreve nada no LogQL.
        linhas = self._fontes.logs(desde, ate, servico, so_erros)
        achadas = [(s, texto, quando) for s, texto, quando in linhas if contem.casefold() in texto.casefold()]
        aviso = f"{len(achadas)} de {len(linhas)} linhas lidas"
        if len(linhas) >= LIMITE_DE_LINHAS:
            aviso += f" [cortado: só as {LIMITE_DE_LINHAS} mais novas do período. Para ver antes, aumente fim_min]"
        return "\n".join(
            [aviso]
            + [
                f"{g['vezes']}x {_hora(g['primeira'])} a {_hora(g['ultima'])}: {g['texto']}"
                for g in agrupar(achadas, 10)
            ]
        )

    def _traces(self, servico, inicio_min, fim_min, so_erros):
        desde, ate = self._periodo(servico, inicio_min, fim_min)
        traces = self._fontes.traces(servico, desde, ate, so_erros)
        if not traces:
            return f"Nenhum trace {'com falha ' if so_erros else ''}no período."
        achados = [_trace(id, etapas) for id, etapas in traces.items()]
        if sum(map(len, traces.values())) >= MAX_ETAPAS:
            achados.insert(0, f"[cortado: só as {MAX_ETAPAS} primeiras etapas. Estes traces podem estar incompletos]")
        return "\n\n".join(achados)

    def _cluster(self, tipo, nome):
        caminho, resumir = {
            "deployments": (DEPLOYMENTS, _deployment),
            "pods": (PODS, _pod),
            "eventos": ("/api/v1/namespaces/solidarytech/events", _evento),
        }[tipo]
        achados, falta = [resumir(item) for item in self._fontes.cluster(caminho)], []
        if tipo == "deployments":
            try:
                achados += [_rollout(item) for item in self._fontes.cluster(ROLLOUTS)]
            except FonteFora as erro:
                falta = [f"[não consegui ver os serviços em blue/green: {erro}]"]
        achados = [a for a in achados if a["nome"].startswith(nome)]
        if tipo == "eventos":
            achados.sort(key=lambda evento: evento["quando"], reverse=True)
        return "\n".join(falta + [json.dumps(a, ensure_ascii=False) for a in achados]) or "Nada encontrado."

    def _mudanca(self, repositorio, versao, arquivo):
        if repositorio not in REPOSITORIOS:
            raise ValueError(f"repositório {repositorio} não existe")
        # O texto entra no endereço do pedido: sem isto, ela poderia pedir outra página do GitHub.
        if not COMMIT.fullmatch(versao):
            raise ValueError("versao é o código do commit, de 7 a 40 letras e números")
        return em_texto(self._fontes.mudanca(repositorio, versao), arquivo)

    def _mudanca_aws(self, id):
        if not EVENTO.fullmatch(id):
            raise ValueError("id é o código da mudança que está nos fatos")
        m = self._fontes.aws.mudanca(id)
        falha = f", FALHOU: {m['falha']}" if m["falha"] else ""
        return f"{m['quando']} {m['servico']} {m['acao']}, por {m['quem']}{falha}\nRecurso: {m['recurso']}\n{m['pedido']}"

    def _banco_ou_fila(self, recurso, inicio_min, fim_min):
        if recurso not in RECURSOS:
            raise ValueError(f"recurso {recurso} não existe")
        desde, ate = self._intervalo(inicio_min, fim_min)
        # O CloudWatch só aceita múltiplos de 60.
        passo_s = 60 * max(1, round((ate - desde).total_seconds() / PONTOS / 60))
        medidas = self._fontes.aws.medidas([recurso], desde, ate, passo_s)[recurso]
        # Num período longo, a média de 2 h esconde um pico de 10 min.
        linhas = [f"[um ponto a cada {passo_s // 60} min: cpu_pct é a média, e o resto é o pior valor]"]
        for medida, pontos in medidas.items():
            linhas.append(f"{medida}: {' '.join(f'{_hora(quando)}={valor:g}' for quando, valor in pontos) or 'nenhum dado no período'}")
        return "\n".join(linhas)


def em_brasilia(texto):
    # O Kubernetes fala em UTC: misturado com as métricas, trocaria a ordem dos fatos.
    return EM_UTC.sub(_convertido, texto)


def _convertido(achado):
    try:
        return f"{datetime.fromisoformat(achado[0]).astimezone(BRASILIA):%d/%m %Hh%M:%S}"
    except ValueError:
        # Um log pode citar uma data que não existe, e ela pode ser a pista.
        return achado[0]


def _exigir_alvo(consulta):
    # Sem o nome da métrica, o Thanos abriria todas as séries do cluster, no meio de um incidente.
    for metrica, filtros in SELETOR.findall(consulta):
        if metrica.lower() in PALAVRAS and not ALVO.search(filtros):
            raise ValueError('escreva o nome da métrica, ou filtre por namespace="solidarytech"')


def _rotulos(metrica):
    # Com id, a série vem do container, e o name dela é só um código.
    fora = RUIDO | {"__name__"} | ({"name"} if "id" in metrica else set())
    rotulos = ", ".join(f'{k}="{v}"' for k, v in sorted(metrica.items()) if k not in fora)
    return f"{metrica.get('__name__', '')}{{{rotulos}}}"


def _pontos(valores):
    return " ".join(f"{_hora(datetime.fromtimestamp(t, UTC))}={float(v):.4g}" for t, v in valores)


def _trace(id, etapas):
    if not etapas:
        return f"trace {id}: nenhuma etapa voltou"
    comeco = min(e["inicio"] for e in etapas)
    ids = {e["id"] for e in etapas}
    filhas = defaultdict(list)
    for etapa in sorted(etapas, key=lambda e: e["inicio"]):
        # Sem a etapa de cima, que o Datadog pode não ter guardado, ela vai para a raiz.
        filhas[etapa["pai"] if etapa["pai"] in ids else None].append(etapa)

    def descer(pai, nivel):
        for e in filhas[pai]:
            quando = round((e["inicio"] - comeco).total_seconds() * 1000)
            falha = f" FALHOU: {e['motivo'][:MAX_MOTIVO] or 'sem motivo'}" if e["falhou"] else ""
            yield f"{'  ' * nivel}{e['servico']} {e['etapa'][:80]}: aos {quando} ms, durou {e['ms']:g} ms{falha}"
            yield from descer(e["id"], nivel + 1)

    return "\n".join([f"trace {id}, {_hora(comeco)}, {len(etapas)} etapas", *descer(None, 1)])


def _hora(momento):
    return momento.astimezone(BRASILIA).strftime("%d/%m %Hh%M")


# Só os campos listados saem: o objeto inteiro traria as variáveis de ambiente.
def _deployment(item):
    container = item["spec"]["template"]["spec"]["containers"][0]
    estado = item.get("status", {})
    return {
        "nome": item["metadata"]["name"],
        "criado": item["metadata"].get("creationTimestamp"),
        "imagem": container["image"].rpartition("/")[2],
        "esperados": item["spec"].get("replicas"),
        "prontos": estado.get("readyReplicas", 0),
        "recursos": container.get("resources", {}),
        "condicoes": [
            f"{c['type']}={c['status']} {c.get('reason', '')} desde {c.get('lastUpdateTime', '?')}"
            for c in estado.get("conditions", [])
        ],
    }


def _rollout(item):
    """Durante a troca há duas versões de pé: a imagem é a do Git, e os prontos somam as duas."""
    achado, estado = _deployment(item), item.get("status", {})
    return {
        "troca": f"a versão do Git recebe {peso_da_nova(estado)}% dos pedidos. {situacao(estado)}",
        "imagem_do_git": achado.pop("imagem"),
        "prontos_das_duas_versoes": achado.pop("prontos"),
        **achado,
    }


def _pod(item):
    estado = item["status"]
    return {
        "nome": item["metadata"]["name"],
        "no": item["spec"].get("nodeName"),
        "fase": estado.get("phase"),
        "inicio": estado.get("startTime"),
        "containers": [
            {
                "nome": c["name"],
                "pronto": c.get("ready"),
                "reinicios": c.get("restartCount", 0),
                "estado": c.get("state", {}),
                "fim_anterior": c.get("lastState", {}).get("terminated"),
            }
            for c in estado.get("containerStatuses", [])
        ],
        "problemas": [
            f"{c['type']}={c['status']} {c.get('message', '')}"
            for c in estado.get("conditions", [])
            if c["status"] != "True" and c["type"] in ("Ready", "PodScheduled", "Initialized", "ContainersReady")
        ],
    }


def _evento(item):
    return {
        "quando": item.get("lastTimestamp") or item.get("eventTime") or item["metadata"]["creationTimestamp"],
        "nome": item["involvedObject"]["name"],
        "tipo": item.get("type"),
        "motivo": item.get("reason"),
        "vezes": item.get("count") or 1,
        "texto": item.get("message", "")[:300],
    }
