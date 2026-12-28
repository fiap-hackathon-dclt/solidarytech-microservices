import re

# O domínio pode faltar: um corte de texto no meio do endereço ainda deixaria o nome. O sha256 é de uma imagem.
# Antes do @ vai ao menos uma letra ou número: "+@pytest.fixture", num PR, não é um endereço.
# "cd.yml@v3.0.0" é versão. O "v" é obrigatório: sem ele, "maria@163", cortado, escaparia.
EMAIL = re.compile(r"(?<![\w.+-])[.+-]*\w[\w.+-]*@(?!sha256|v\d+(?:\.\d+)*(?![\w-]|\.\w))[\w-]*(?:\.[\w-]+)*")


def sem_email(dado):
    if isinstance(dado, str):
        return EMAIL.sub("[e-mail]", dado)
    if isinstance(dado, dict):
        return {sem_email(chave): sem_email(valor) for chave, valor in dado.items()}
    if isinstance(dado, (list, tuple)):
        return [sem_email(item) for item in dado]
    return dado
