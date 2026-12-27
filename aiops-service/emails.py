import re

# O domínio pode faltar: um corte de texto no meio do endereço ainda deixaria o nome. O sha256 é de uma imagem.
EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@(?!sha256)[\w-]*(?:\.[\w-]+)*")


def sem_email(texto):
    return EMAIL.sub("[e-mail]", texto)
