import time

import pytest

import perguntas
from conftest import AGORA, ModeloFalso, entregar, pedir
from consultas import Consultas
from fontes import TEMPO_LIMITE, FonteFora
from investigacao import RESERVA_S, investigar
from modelo import IaFora, SemTempo

PODS = pedir("ver_cluster", tipo="pods", nome="")


@pytest.fixture
def rodar(alerta, fontes):
    def rodar(modelo, segundos=300, maximo=15):
        fatos = perguntas.fazer(alerta, fontes, AGORA)
        return investigar(alerta, fatos, Consultas(fontes, AGORA), modelo, time.monotonic() + segundos, maximo)

    return rodar


def test_consulta_e_depois_entrega(rodar):
    raciocinio = {"type": "reasoning", "encrypted_content": "x"}
    modelo = ModeloFalso([raciocinio, PODS], entregar())

    feita = rodar(modelo)

    assert feita.diagnostico["hipotese"] == "O banco recusou conexões."
    assert [p["fonte"] for p in feita.passos] == ["cluster"]
    # O raciocínio e o pedido voltam junto com a resposta.
    assert modelo.conversas[1][1:3] == [raciocinio, PODS]
    assert modelo.conversas[1][3]["call_id"] == PODS["call_id"]
    assert "[restam 14 consultas]" in modelo.conversas[1][3]["output"]


def test_no_limite_de_consultas_a_entrega_e_obrigatoria(rodar):
    modelo = ModeloFalso([PODS, PODS], [PODS, PODS], entregar())

    feita = rodar(modelo, maximo=3)

    assert len(feita.passos) == 3
    assert modelo.conversas[2][-1]["output"].startswith("Limite de consultas")
    assert modelo.escolhas == ["required", "required", {"type": "function", "name": "entregar_diagnostico"}]
    assert feita.diagnostico


def test_no_fim_do_tempo_a_entrega_e_obrigatoria(rodar):
    modelo = ModeloFalso(entregar())

    rodar(modelo, segundos=RESERVA_S - 1)

    assert modelo.escolhas == [{"type": "function", "name": "entregar_diagnostico"}]


def test_insistir_depois_do_limite_termina_sem_hipotese(rodar):
    feita = rodar(ModeloFalso([PODS]), maximo=2)

    assert feita.diagnostico is None and "sem entregar" in feita.falha
    assert len(feita.passos) == 2


@pytest.mark.parametrize(
    ("saida", "falha"),
    [
        (IaFora("a OpenAI recusou a chave"), "recusou a chave"),
        ([{"type": "message", "content": []}], "sem entregar"),
        ([pedir("entregar_diagnostico", confianca="alta")], "erro inesperado"),
        (entregar(confianca="altíssima"), "fora do formato"),
    ],
)
def test_ia_com_problema_nunca_derruba_o_servico(rodar, saida, falha):
    feita = rodar(ModeloFalso(saida))

    assert feita.diagnostico is None and falha in feita.falha


def test_hipotese_sem_evidencia_nao_passa(rodar):
    feita = rodar(ModeloFalso(entregar(confianca="alta", evidencias=[" "])))

    assert feita.diagnostico["confianca"] == "sem_hipotese"


def test_consulta_lenta_nao_come_o_tempo_da_conclusao(rodar, fontes, relogio):
    def muda(*args):
        relogio.agora += TEMPO_LIMITE
        raise FonteFora("não respondeu em 10 s")

    modelo = ModeloFalso([PODS] * 15, entregar())
    original = modelo.pedir

    def pedir_(*args):
        fontes.cluster = muda
        return original(*args)

    modelo.pedir = pedir_

    feita = rodar(modelo, segundos=100)

    assert feita.diagnostico
    # De 100 s, 60 são da conclusão: cabem 4 consultas de 10 s.
    assert len(feita.passos) == 4
    assert modelo.prazos[-1] >= RESERVA_S - TEMPO_LIMITE


def test_ia_lenta_ainda_conclui_com_a_reserva(rodar, relogio):
    modelo = ModeloFalso([PODS], SemTempo("a OpenAI não respondeu a tempo"), entregar())
    original = modelo.pedir

    def pedir_(*args):
        relogio.agora += args[-1] if len(modelo.conversas) == 1 else 5
        return original(*args)

    modelo.pedir = pedir_

    feita = rodar(modelo)

    assert feita.diagnostico and len(feita.passos) == 1
    assert modelo.prazos == [240, 235, RESERVA_S]
    assert modelo.escolhas[-1] == {"type": "function", "name": "entregar_diagnostico"}


def test_data_impossivel_num_log_nao_derruba_a_hipotese(rodar, fontes):
    fontes.linhas = [("donation-service", 'parsing time "2026-02-30T10:00:00Z": day out of range')]

    assert rodar(ModeloFalso(entregar())).diagnostico
