import json
from datetime import timedelta

import pytest

from conftest import AGORA
from consultas import FERRAMENTAS, MAX_LETRAS, MAX_SERIES, Consultas
from fontes import FonteFora


def fazer(fontes, ferramenta, /, **argumentos):
    return Consultas(fontes, AGORA).fazer(ferramenta, json.dumps(argumentos))


def test_metrica_mostra_rotulos_horario_e_valor(fontes):
    fontes.resultado = [({"__name__": "x", "http_route": "/donations"}, [[1798396965, "0.1064"]])]

    fonte, texto, falha = fazer(fontes, "consultar_metricas", consulta="x", inicio_min=60)

    assert (fonte, falha) == ("Thanos", "")
    assert texto == 'x{http_route="/donations"} 27/12 15h42=0.1064'
    assert fontes.pedidos == [("x", timedelta(hours=1), 300)]


def test_horario_do_cluster_sai_em_brasilia(fontes):
    fontes.objetos["pods"] = [
        {"metadata": {"name": "p"}, "spec": {}, "status": {"startTime": "2026-12-28T01:02:03Z"}},
    ]

    assert '"inicio": "27/12 22h02:03"' in fazer(fontes, "ver_cluster", tipo="pods", nome="")[1]


def test_series_demais_sao_cortadas_com_aviso(fontes):
    fontes.resultado = [({"pod": str(n)}, [[0, "1"]]) for n in range(140)]

    _, texto, _ = fazer(fontes, "consultar_metricas", consulta="x", inicio_min=0)

    assert texto.startswith(f"[cortado: {MAX_SERIES} de 140 séries")
    assert len(texto.splitlines()) == MAX_SERIES + 1


def test_resposta_grande_e_cortada_com_aviso(fontes):
    fontes.resultado = [({"rotulo": "x" * 500}, [[0, "1"]]) for _ in range(20)]

    _, texto, _ = fazer(fontes, "consultar_metricas", consulta="x", inicio_min=0)

    assert len(texto) < MAX_LETRAS + 100
    assert "[cortado:" in texto


def test_metrica_vazia_nao_vira_zero(fontes):
    assert fazer(fontes, "consultar_metricas", consulta="x", inicio_min=0)[1].startswith("Nenhuma série")


def test_erro_do_thanos_volta_para_a_ia_corrigir(fontes):
    fontes.fora["thanos"] = FonteFora("HTTP 400: parse error")

    assert fazer(fontes, "consultar_metricas", consulta="sum(", inicio_min=0) == ("Thanos", "", "HTTP 400: parse error")


def test_logs_filtram_a_palavra_e_agrupam(fontes):
    fontes.linhas = [("ngo-service", f"conexão recusada {n}") for n in range(3)] + [("ngo-service", "outra coisa")]

    _, texto, _ = fazer(fontes, "buscar_logs", servico="ngo-service", inicio_min=30, fim_min=0, contem="RECUSADA", so_erros=True)

    assert texto.splitlines()[0] == "3 de 4 linhas lidas"
    assert "3x" in texto and "outra coisa" not in texto
    assert fontes.pedidos == [("ngo-service", True, timedelta(minutes=30), timedelta(0))]


def test_logs_alcancam_o_comeco_do_incidente(fontes):
    fazer(fontes, "buscar_logs", servico="ngo-service", inicio_min=60, fim_min=45, contem="", so_erros=True)

    assert fontes.pedidos == [("ngo-service", True, timedelta(minutes=60), timedelta(minutes=45))]


@pytest.mark.parametrize(("inicio", "fim"), [(30, 30), (10, 40), (5000, 4000)])
def test_periodo_vazio_volta_explicado(fontes, inicio, fim):
    pedido = {"servico": "ngo-service", "inicio_min": inicio, "fim_min": fim, "contem": "", "so_erros": True}

    _, texto, falha = fazer(fontes, "buscar_logs", **pedido)

    assert texto == "" and "inicio_min precisa ser maior" in falha
    assert fontes.pedidos == []


@pytest.mark.parametrize("servico", ["argocd", 'x"} or {a="b'])
def test_logs_so_dos_nossos_servicos(fontes, servico):
    _, texto, falha = fazer(fontes, "buscar_logs", servico=servico, inicio_min=5, fim_min=0, contem="", so_erros=False)

    assert texto == "" and "não existe" in falha
    assert fontes.pedidos == []


def test_cluster_nao_mostra_variavel_de_ambiente(fontes):
    container = {"image": "r/donation-service:abc", "env": [{"name": "DB_PASSWORD", "value": "s3nha"}]}
    molde = {"template": {"spec": {"containers": [container]}}}
    fontes.objetos["deployments"] = [{"metadata": {"name": "donation-service"}, "spec": molde, "status": {}}]

    _, texto, falha = fazer(fontes, "ver_cluster", tipo="deployments", nome="donation")

    assert falha == "" and "donation-service:abc" in texto
    assert "s3nha" not in texto and "DB_PASSWORD" not in texto


@pytest.mark.parametrize(
    ("nome", "argumentos"),
    [
        ("apagar_pod", "{}"),
        ("ver_cluster", "{}"),
        ("ver_cluster", "não é json"),
        ("ver_cluster", '{"tipo": "secrets", "nome": ""}'),
    ],
)
def test_pedido_fora_da_lista_nao_e_feito(fontes, nome, argumentos):
    _, texto, falha = Consultas(fontes, AGORA).fazer(nome, argumentos)

    assert texto == "" and falha


def test_ferramentas_no_modo_estrito():
    for ferramenta in FERRAMENTAS:
        campos = ferramenta["parameters"]
        assert ferramenta["strict"] and campos["additionalProperties"] is False
        assert campos["required"] == list(campos["properties"])


@pytest.mark.parametrize(
    "metrica", [({"name": "ngo-service"}, {"name": "donation-service"}), ({"__name__": "a"}, {"__name__": "b"})]
)
def test_series_diferentes_nao_saem_iguais(fontes, metrica):
    fontes.resultado = [(m, [[0, "1"]]) for m in metrica]

    linhas = fazer(fontes, "consultar_metricas", consulta="x", inicio_min=0)[1].splitlines()

    assert linhas[0] != linhas[1]


def test_id_do_container_nao_ocupa_espaco(fontes):
    fontes.resultado = [({"__name__": "m", "pod": "p", "id": "/kubepods/1", "name": "0a1b"}, [[0, "1"]])]

    assert fazer(fontes, "consultar_metricas", consulta="x", inicio_min=0)[1].startswith('m{pod="p"} ')


@pytest.mark.parametrize(
    "consulta",
    [
        '{__name__=~".+"}',
        'count({job="apiserver"})',
        'up or {job=~".+"}',
        'topk(5, count by (pod) ({pod!=""}))', '1 == bool {job=~".+"}', 'up atan2 {job=~".+"}',
     'up * on (pod) group_left {job=~".+"}', 'up / on (pod) group_right {job=~".+"}', '{__name__!="up"}',
        '{namespace!="solidarytech"}',
        '{namespace!~"solidarytech"}',
        '{namespace=~"solidarytech|.+"}',
    ],
)
def test_consulta_a_tudo_nao_chega_ao_thanos(fontes, consulta):
    _, texto, falha = fazer(fontes, "consultar_metricas", consulta=consulta, inicio_min=0)

    assert texto == "" and "nome da métrica" in falha
    assert fontes.pedidos == []


@pytest.mark.parametrize(
    "consulta",
    [
        "up",
        "sum(rate(x[5m]))",
        'label_replace(up, "a", "$1", "pod", "(.{3}).*")',
        'm {http_route="/ngos/{id}"}',
        'count by (__name__) ({namespace="solidarytech"})',
        '{__name__=~"solidarytech_.*"}',
        '{__name__="up"}',
        '1 == bool up{job="x"}',
    ],
)
def test_consulta_com_alvo_passa(fontes, consulta):
    assert fazer(fontes, "consultar_metricas", consulta=consulta, inicio_min=0)[2] == ""


def test_data_impossivel_num_log_nao_esconde_a_linha(fontes):
    fontes.linhas = [("donation-service", "data 2026-02-30T10:00:00Z inválida")]

    pedido = {"servico": "donation-service", "inicio_min": 5, "fim_min": 0, "contem": "", "so_erros": True}

    _, texto, falha = fazer(fontes, "buscar_logs", **pedido)

    assert falha == "" and "2026-02-30T10:00:00Z" in texto
