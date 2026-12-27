import re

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
    # O resto se reconhece pelo nome do campo.
    (
        re.compile(
            r"(?i)((?:password|passwd|pwd|senha|secret|token|api[_-]?key)(?:_access_key)?[\"']?\s*[=:]\s*)"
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
