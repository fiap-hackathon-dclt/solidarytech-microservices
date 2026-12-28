import re
from ipaddress import ip_address

SEGREDO = "[segredo]"

SEGREDOS = (
    # Some só a senha: o endereço do banco é pista.
    (re.compile(r"(://[^\s:/@]+:)[^\s/]+@"), rf"\1{SEGREDO}@"),
    (re.compile(r"(?i)(\bbearer\s+)[\w.~+/=-]{8,}"), rf"\1{SEGREDO}"),
    # Quem tem formato próprio: AWS, JWT, OpenAI, GitHub e o webhook do Slack.
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), SEGREDO),
    # O começo exige o que vem antes: com \b, um texto só de "eyJ-" levaria segundos.
    (re.compile(r"(?<![\w-])eyJ[\w-]+\.[\w-]+\.[\w-]*"), SEGREDO),
    (re.compile(r"\bsk-[\w-]{16,}"), SEGREDO),
    (re.compile(r"\b(?:gh[pousr]|github_pat)_\w{20,}"), SEGREDO),
    (re.compile(r"https://hooks\.slack\.com/\S+"), SEGREDO),
    # O resto se reconhece pelo nome do campo. Num ARN, "secret" vem antes do nome do segredo, e o nome é pista.
    (
        re.compile(
            r"(?i)((?:password|passwd|pwd|senha|(?<!\d{12}:)(?<!\*:)secret|token|api[_-]?key)(?:_access_key)?[\"']?\s*[=:]\s*)"
            r"(?!\[segredo\])(?:\"[^\"]*\"|'[^']*'|[^\s\"',;&]{4,})"
        ),
        rf"\1{SEGREDO}",
    ),
)


def sem_segredo(dado):
    if isinstance(dado, str):
        for formato, marcador in SEGREDOS:
            dado = formato.sub(marcador, dado)
        return dado
    if isinstance(dado, dict):
        return {chave: sem_segredo(valor) for chave, valor in dado.items()}
    if isinstance(dado, list):
        return [sem_segredo(item) for item in dado]
    return dado


# O de quem administra a conta aparece nas regras de rede. O interno fica: ele pode ser a pista.
IP = re.compile(
    r"(?<![\d.vV])\d{1,3}(?:\.\d{1,3}){3}(?!\d|\.\d)"
    r"|(?<![\w.:])[0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){2,7}(?![\w:]|\.\d)"
)


def sem_ip_publico(texto):
    return IP.sub(_ip, texto)


def _ip(achado):
    try:
        return "[ip]" if ip_address(achado[0]).is_global else achado[0]
    except ValueError:
        return achado[0]


PESSOA = "[usuário]"
ARN_DE_PESSOA = re.compile(r"(:user/)[^\s\"',]+")


def sem_pessoa(dado):
    if isinstance(dado, str):
        return ARN_DE_PESSOA.sub(rf"\1{PESSOA}", dado)
    if isinstance(dado, dict):
        return {c: PESSOA if c.lower() == "username" else sem_pessoa(valor) for c, valor in dado.items()}
    if isinstance(dado, list):
        return [sem_pessoa(item) for item in dado]
    return dado
