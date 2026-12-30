import re
from datetime import datetime

from fontes import FonteFora

SERVICOS_NO_GIT = "solidarytech-microservices"
CONFIG_NO_GIT = "solidarytech-gitops"
CAMINHO_CRITICO = "donation-service"
PROMOCAO = re.compile(r"chore: promote (\S+) to ([0-9a-f]{7})")
NUMERO = re.compile(r"\(PR #(\d+)\)")
DO_SERVICO = re.compile(r"apps/([^/]+)/")
DE_TODOS = "charts/base/"
DEPENDENCIA = re.compile(r"(?:^|/)(?:go\.mod|requirements\.txt|docker-compose\.yml)$")
TESTE = re.compile(r"(?:^|[/_])(?:conf)?tests?[/_.]")
SEM_CODIGO = re.compile(r"\.md$|(?:^|/)go\.sum$|\.lock\.hcl$")
# De dias atrás, o que é só documentação ou só do próprio auxiliar não ocupa vaga.
SEM_EFEITO = re.compile(r"^docs\b|^\w+\(aiops")
MAX_PRS = 5
MAX_LETRAS = 4000
# Com 4.000, 4 em cada 10 PRs perdiam parte do código.
MAX_LETRAS_DO_PR = 12000
NENHUM = {"abertos": [], "sobraram": 0}


def abrir(fontes, mudancas, deployments, servico, desde):
    """Abre as mudanças que a IA é obrigada a avaliar. Escolher é do código: por conta própria, ela às vezes não abria nenhuma."""
    escolhidos, sobraram = _escolher(mudancas, deployments, servico, desde)
    abertos, falha = [], ""
    for pr in escolhidos:
        mudanca = {}
        # Se o GitHub recusou um, insistir nos outros só gastaria o tempo da análise.
        if not falha:
            try:
                mudanca = fontes.abrir(pr["repositorio"], pr["versao"])
            except FonteFora as erro:
                falha = str(erro)
        linhas = cortar(em_texto(mudanca), MAX_LETRAS_DO_PR) if mudanca else ""
        lido = {"titulo": mudanca.get("titulo", pr["titulo"]), "em_parte": bool(mudanca) and _faltou_codigo(mudanca)}
        lido["quando"] = pr["quando"] or mudanca.get("quando", "")
        lido["no_cluster"] = _no_cluster(pr, mudanca, deployments, mudancas, servico, desde)
        abertos.append({**pr, **lido, "linhas": linhas, "falha": falha})
    return {"abertos": abertos, "sobraram": sobraram}


def _escolher(mudancas, deployments, servico, desde):
    promocoes = [PROMOCAO.match(m["titulo"]) for m in mudancas]
    # O próprio auxiliar não mexe nas doações.
    donos = {}
    for dono, versao in (p.groups() for p in promocoes if p and p[1] != "aiops-service"):
        donos[versao] = donos.get(versao, "") + dono
    do_auxiliar = {p[2] for p in promocoes if p} - donos.keys()

    do_alerta, outros, chegou, de_carona, carona = {}, {}, {}, set(), None
    for m, promocao in zip(reversed(mudancas), reversed(promocoes), strict=True):
        repositorio, versao, quando = m["repositorio"], m["versao"], m["quando"]
        if promocao:
            repositorio, versao = SERVICOS_NO_GIT, promocao[2]
        if versao in do_auxiliar or (promocao and promocao[1] == "aiops-service"):
            continue
        lista = do_alerta if servico.removesuffix("-service") in donos.get(versao, m["titulo"]) else outros
        if repositorio == SERVICOS_NO_GIT and versao not in donos:
            # Um merge no código só chega ao cluster promovido, ou de carona na promoção de um mais novo.
            if carona is None:
                continue
            lista, quando = carona
            if _antes(m["quando"], desde):
                de_carona.add(versao)
        elif not promocao and versao in donos:
            carona = lista, chegou.get(versao, quando)
        lista[versao] = repositorio
        # A promoção vem antes do merge nesta volta, e é ela que leva o código ao cluster.
        chegou.setdefault(versao, quando)
    achados = {**outros, **do_alerta}
    titulos = {m["versao"]: m["titulo"] for m in mudancas}
    antigas = {versao for versao in achados if _antes(chegou[versao], desde)}
    # As da última hora na frente, qualquer que seja o serviço: sorted() não mexe na ordem dentro de cada grupo.
    ordem = [*do_alerta, *(versao for versao in outros if versao not in do_alerta)]
    ordem = [versao for versao in ordem if versao not in antigas or not SEM_EFEITO.search(titulos.get(versao, ""))]
    # Um código de dias atrás que pegou carona agora não tira a vaga de quem entrou agora.
    ordem = sorted(ordem, key=lambda versao: (versao in antigas, versao in de_carona))[:MAX_PRS]
    # Mesmo antiga: ligar uma opção hoje pode acordar um defeito que entrou dias antes.
    no_ar = (deployments.get(servico) or deployments.get(CAMINHO_CRITICO) or {}).get("versao")
    if no_ar and no_ar not in ordem:
        ordem.append(no_ar)
    escolhidos = [
        {"repositorio": achados.get(v, SERVICOS_NO_GIT), "versao": v, "titulo": titulos.get(v, ""), "quando": chegou.get(v, ""), "no_ar": v == no_ar}
        for v in ordem
    ]
    return escolhidos, len(achados.keys() - antigas - set(ordem))


def _antes(quando, desde):
    return datetime.fromisoformat(quando) < desde


def _no_cluster(pr, mudanca, deployments, mudancas, servico, desde):
    """A hora em que a configuração chegou. Ela não muda a imagem: o sinal é um deploy do serviço depois do merge."""
    # O ambiente renasce toda manhã: num PR antigo, o deploy de hoje é a subida, e não a chegada dele.
    if pr["repositorio"] != CONFIG_NO_GIT or not mudanca or _antes(pr["quando"], desde):
        return ""
    nomes = [arquivo["nome"] for arquivo in mudanca["arquivos"]]
    servicos = {achado[1] for nome in nomes if (achado := DO_SERVICO.match(nome))}
    if any(nome.startswith(DE_TODOS) for nome in nomes):
        servicos |= deployments.keys()
    # O Argo CD atualiza cada serviço na sua vez: a hora que interessa é a do serviço do alerta.
    horas = [hora_do_deploy(s, mudanca["quando"], deployments, mudancas) for s in servicos & {servico} or servicos]
    return min(filter(None, horas), default="")


def hora_do_deploy(servico, merge, deployments, mudancas):
    quando = ((deployments.get(servico) or {}).get("deploy") or {}).get("quando", "")
    # O cluster só guarda a hora do último deploy: com outra mudança no meio, ela pode ser da outra.
    no_meio = [m["titulo"] for m in mudancas if m["repositorio"] == CONFIG_NO_GIT and merge < m["quando"] <= quando]
    de_outra = any(not (promocao := PROMOCAO.match(titulo)) or promocao[1] == servico for titulo in no_meio)
    return "" if quando < merge or de_outra else quando


def em_texto(mudanca, arquivo=""):
    # Se for preciso cortar, o código fica.
    achados = sorted((a for a in mudanca["arquivos"] if arquivo in a["nome"]), key=_por_ultimo)
    return "\n".join([_cabecalho(mudanca), *(_bloco(a) for a in achados)])


def _cabecalho(mudanca):
    nomes = ", ".join(f"{a['nome']} (+{a['mais']} -{a['menos']})" for a in mudanca["arquivos"])
    return f"{mudanca['quando']} {mudanca['titulo']}\nArquivos: {nomes}"


def _bloco(arquivo):
    return f"\n{arquivo['nome']}\n{arquivo['diff'] or 'sem linhas para mostrar'}"


def _por_ultimo(arquivo):
    nome = arquivo["nome"]
    if SEM_CODIGO.search(nome):
        return 3
    return 2 if TESTE.search(nome) else int(bool(DEPENDENCIA.search(nome)))


def _faltou_codigo(mudanca):
    codigo = [a for a in mudanca["arquivos"] if _por_ultimo(a) < 2]
    # O GitHub não manda as linhas de um arquivo grande demais.
    sem_linhas = any(a["mais"] + a["menos"] and not a["diff"] for a in codigo)
    return sem_linhas or len("\n".join([_cabecalho(mudanca), *(_bloco(a) for a in codigo)])) > MAX_LETRAS_DO_PR


def cortar(texto, limite=MAX_LETRAS):
    if len(texto) <= limite:
        return texto
    return texto[:limite] + f"\n[cortado: {limite} de {len(texto)} letras. Peça algo mais específico]"


def nome(pr):
    # O do merge é o último: um título pode citar outro PR.
    numeros = NUMERO.findall(pr["titulo"])
    return f"PR #{numeros[-1]} do {pr['repositorio']}" if numeros else f"commit {pr['versao']} do {pr['repositorio']}"


def citados(texto):
    """Os números de PR que aparecem num texto."""
    return set(re.findall(r"(?i)(?:#|\bPR\s+|\bpull request\s+)#?(\d+)", texto))
