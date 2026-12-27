import json
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class Alerta:
    nome: str
    titulo: str
    severidade: str
    servico: str
    inicio: datetime
    disparado: bool


def traduzir(corpo):
    dados = json.loads(corpo)
    inicio = datetime.fromisoformat(dados["inicio"])
    if inicio.tzinfo is None:
        inicio = inicio.replace(tzinfo=UTC)
    return Alerta(
        nome=dados["alerta"],
        titulo=dados["titulo"],
        severidade=dados["severidade"],
        servico=dados["servico"],
        inicio=inicio,
        disparado=dados["estado"] == "firing",
    )
