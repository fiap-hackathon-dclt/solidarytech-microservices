from datetime import datetime

import pytest

import perguntas
import prs
from conftest import AGORA, INICIO
from fontes import FonteFora

QUANDO = "2026-12-28T18:%02d:00Z"
DESDE = datetime.fromisoformat(QUANDO % 0)
CODIGO, GITOPS, IAC = "solidarytech-microservices", "solidarytech-gitops", "solidarytech-iac"


def mudou(minuto, versao, titulo="fix: x", repositorio=IAC):
    return {"repositorio": repositorio, "versao": versao, "quando": QUANDO % minuto, "titulo": titulo}


def promoveu(minuto, servico, versao):
    return mudou(minuto, "ddddddd", f"chore: promote {servico} to {versao}", GITOPS)


def abrir(fontes, *mudancas, servico="donation-service", no_ar="", desde=DESDE):
    aberto = prs.abrir(fontes, list(mudancas), {servico: {"versao": no_ar}} if no_ar else {}, servico, desde)
    return [(pr["repositorio"], pr["versao"], pr["no_ar"]) for pr in aberto["abertos"]], aberto["sobraram"]


def test_os_do_servico_do_alerta_vem_primeiro_e_depois_os_mais_novos(fontes):
    mudancas = [
        promoveu(1, "donation-service", "1111111"),
        mudou(2, "2222222"),
        mudou(3, "3333333", "feat: mais memória para o donation (PR #9)", GITOPS),
        mudou(4, "4444444"),
        promoveu(5, "ngo-service", "5555555"),
        mudou(6, "6666666"),
    ]

    escolhidos, sobraram = abrir(fontes, *mudancas)

    assert escolhidos[:3] == [(GITOPS, "3333333", False), (CODIGO, "1111111", False), (IAC, "6666666", False)]
    assert [versao for _, versao, _ in escolhidos[3:]] == ["5555555", "4444444"] and sobraram == 1


def test_a_ultima_hora_vem_antes_e_as_antigas_so_completam(fontes):
    mudancas = [
        mudou(1, "1111111"),
        mudou(2, "2222222", "feat(donation): x", GITOPS),
        mudou(3, "3333333", "feat(donation): y", GITOPS),
        mudou(4, "4444444"),
        mudou(5, "5555555", "feat(donation): z", GITOPS),
        mudou(6, "6666666"),
    ]

    escolhidos, sobraram = abrir(fontes, *mudancas, desde=datetime.fromisoformat(QUANDO % 4))

    # Uma do Terraform de agora não perde a vaga para uma de ontem no serviço do alerta.
    assert [versao for _, versao, _ in escolhidos] == ["5555555", "6666666", "4444444", "3333333", "2222222"]
    # A antiga que ficou de fora não é "da última hora".
    assert sobraram == 0


def test_codigo_antigo_promovido_agora_conta_como_de_agora(fontes):
    antigos = [mudou(1, "1111111", "x", CODIGO), mudou(2, "2222222", "x", CODIGO), mudou(3, "3333333", "feat(donation): y", GITOPS)]

    escolhidos, _ = abrir(fontes, *antigos, promoveu(9, "ngo-service", "2222222"), desde=datetime.fromisoformat(QUANDO % 5))

    # A 1111111 foi de carona: chegou ao cluster junto com a promovida.
    assert [versao for _, versao, _ in escolhidos] == ["2222222", "1111111", "3333333"]


def test_versao_no_ar_entra_mesmo_antiga_e_alem_do_limite(fontes):
    mudancas = [mudou(n, str(n) * 7) for n in (1, 2, 3)]

    escolhidos, sobraram = abrir(fontes, *mudancas, no_ar="cb0ab43")

    assert len(escolhidos) == 4 and escolhidos[-1] == (CODIGO, "cb0ab43", True) and sobraram == 0


def test_versao_no_ar_que_acabou_de_chegar_nao_repete(fontes):
    assert abrir(fontes, promoveu(1, "donation-service", "1111111"), no_ar="1111111") == ([(CODIGO, "1111111", True)], 0)


def test_versao_promovida_em_dois_servicos_abre_uma_vez(fontes):
    mudancas = [promoveu(1, "donation-service", "1111111"), promoveu(2, "ngo-service", "1111111")]

    assert abrir(fontes, *mudancas) == ([(CODIGO, "1111111", False)], 0)


def test_carona_antiga_nao_tira_a_vaga_de_quem_entrou_agora(fontes):
    antigas = [mudou(n, str(n) * 7, "x", CODIGO) for n in (1, 2, 3, 4, 5)]

    escolhidos, sobraram = abrir(
        fontes, *antigas, mudou(8, "8888888"), promoveu(9, "donation-service", "5555555"), desde=datetime.fromisoformat(QUANDO % 7)
    )

    assert [versao for _, versao, _ in escolhidos] == ["5555555", "8888888", "4444444", "3333333", "2222222"] and sobraram == 1


def test_antiga_so_de_documentacao_ou_do_auxiliar_nao_ocupa_vaga(fontes):
    titulos = ("docs: README", "docs(infra): README", "feat(aiops): x", "fix(aiops-service): x", "feat(infra): docs e aiops")
    mudancas = [mudou(n, str(n) * 7, titulo) for n, titulo in enumerate(titulos, 1)]

    assert [versao for _, versao, _ in abrir(fontes, *mudancas, desde=datetime.fromisoformat(QUANDO % 9))[0]] == ["5555555"]
    # Na última hora, tudo entra: é onde a causa costuma estar.
    assert len(abrir(fontes, *mudancas)[0]) == 5


def test_versao_antiga_promovida_agora_so_no_auxiliar_continua_antiga(fontes):
    mudancas = [promoveu(1, "donation-service", "1111111"), mudou(6, "6666666"), promoveu(8, "aiops-service", "1111111")]

    assert [versao for _, versao, _ in abrir(fontes, *mudancas, desde=datetime.fromisoformat(QUANDO % 5))[0]] == ["6666666", "1111111"]


def test_a_hora_do_codigo_e_a_da_promocao(fontes):
    mudancas = [mudou(1, "1111111", "x", CODIGO), mudou(2, "2222222", "x", CODIGO), promoveu(9, "donation-service", "2222222")]

    abertos = prs.abrir(fontes, mudancas, {"donation-service": {"versao": "cb0ab43"}}, "donation-service", DESDE)["abertos"]

    # A que está no ar há mais de 7 dias não está na lista: vale a hora do merge.
    assert [pr["quando"] for pr in abertos] == [QUANDO % 9, QUANDO % 9, INICIO.isoformat()]


def test_pr_antigo_nao_ganha_a_hora_da_subida_do_ambiente(fontes):
    fontes.abrir = lambda *_: {"quando": QUANDO % 10, "titulo": "x", "arquivos": [arquivo_do_pr(VALUES)]}
    mudancas = [mudou(10, "1111111", repositorio=GITOPS)]

    aberto = prs.abrir(fontes, mudancas, deploys_as(donation=27), "donation-service", datetime.fromisoformat(QUANDO % 20))["abertos"][0]

    assert aberto["no_cluster"] == "" and aberto["quando"] == QUANDO % 10


def test_codigo_sem_promocao_e_o_proprio_auxiliar_ficam_de_fora(fontes):
    assert abrir(fontes, mudou(1, "1111111", repositorio=CODIGO), promoveu(2, "aiops-service", "2222222")) == ([], 0)


def test_alerta_sem_servico_abre_os_mais_novos(fontes):
    assert [versao for _, versao, _ in abrir(fontes, mudou(1, "1111111"), mudou(2, "2222222"), servico="")[0]] == ["2222222", "1111111"]


def test_github_recusando_para_de_insistir_e_avisa_uma_vez(alerta, fontes):
    fontes.entraram = [mudou(1, "1111111"), mudou(2, "2222222"), mudou(3, "3333333")]
    fontes.fora = {"2222222": FonteFora("acabaram os pedidos desta hora")}

    fatos = perguntas.fazer(alerta, fontes, AGORA)

    assert [versao for _, versao in fontes.abertos] == ["3333333", "2222222"]
    assert [bool(pr["falha"]) for pr in fatos["prs"]["abertos"]] == [False, True, True]
    assert fatos["nao_vi"] == ["GitHub, PR sem abrir: acabaram os pedidos desta hora"]


def test_no_corte_o_codigo_vem_antes_dos_testes_e_da_documentacao():
    nomes = ["README.md", "go.sum", "infra/.terraform.lock.hcl", "main_test.go", "tests/test_app.py", "conftest.py", "go.mod", "docker-compose.yml", "latest.go"]
    arquivos = [{"nome": nome, "mais": 1, "menos": 0, "diff": f"+{nome}"} for nome in nomes]

    texto = prs.em_texto({"quando": "agora", "titulo": "x", "arquivos": arquivos})

    assert [linha[1:] for linha in texto.splitlines() if linha.startswith("+")] == [nomes[8], *nomes[6:8], *nomes[3:6], *nomes[:3]]


def test_pr_enorme_e_cortado(fontes):
    fontes.abrir = lambda *_: {"quando": "agora", "titulo": "x", "arquivos": [{"nome": "a", "mais": 1, "menos": 0, "diff": "x" * 19000}]}

    aberto = prs.abrir(fontes, [mudou(1, "1111111")], {}, "", DESDE)["abertos"][0]

    assert "[cortado: 12000 de" in aberto["linhas"] and len(aberto["linhas"]) < 12100 and aberto["em_parte"]


@pytest.mark.parametrize(("titulo", "nome"), [("feat: x (PR #45)", "PR #45 do solidarytech-iac"), ("refaz (PR #12) (PR #31)", "PR #31 do solidarytech-iac"), ("fix: y", "commit 1111111 do solidarytech-iac")])
def test_nome_do_pr(titulo, nome):
    assert prs.nome({"titulo": titulo, "repositorio": IAC, "versao": "1111111"}) == nome


@pytest.mark.parametrize(("texto", "numeros"), [("o PR #45 e o PR 46", {"45", "46"}), ("no #7", {"7"}), ("p95 de 45 ms, 30 pedidos", set())])
def test_numeros_de_pr_num_texto(texto, numeros):
    assert prs.citados(texto) == numeros


def test_com_o_cluster_fora_os_prs_da_lista_ainda_abrem(alerta, fontes):
    fontes.entraram, fontes.fora = [mudou(1, "1111111")], {"deployments": FonteFora("sem conexão")}

    assert len(perguntas.fazer(alerta, fontes, AGORA)["prs"]["abertos"]) == 1


def test_resposta_estranha_do_github_nao_derruba_a_analise(alerta, fontes, monkeypatch):
    fontes.entraram = [mudou(1, "1111111")]
    monkeypatch.setattr(fontes, "abrir", lambda *_: {"titulo": "sem os arquivos"})

    fatos = perguntas.fazer(alerta, fontes, AGORA)

    assert fatos["prs"] == prs.NENHUM and fatos["nao_vi"] == ["GitHub, PRs: resposta inesperada"]


def test_pr_que_pegou_carona_na_promocao_entra(fontes):
    a, b = mudou(1, "1111111", "feat: a (PR #1)", CODIGO), mudou(2, "2222222", "feat: b (PR #2)", CODIGO)

    # A esteira cancela a execução do primeiro quando o segundo chega: só ele é promovido, e leva os dois.
    assert abrir(fontes, a, b, promoveu(3, "donation-service", "2222222")) == ([(CODIGO, "2222222", False), (CODIGO, "1111111", False)], 0)
    # O que entrou depois da versão promovida ainda não chegou ao cluster.
    assert abrir(fontes, a, promoveu(2, "donation-service", "1111111"), mudou(3, "2222222", "x", CODIGO)) == ([(CODIGO, "1111111", False)], 0)


def test_a_carona_segue_a_prioridade_de_quem_a_levou(fontes):
    mudancas = [mudou(1, "1111111", "x", CODIGO), mudou(2, "2222222", "x", CODIGO), promoveu(3, "donation-service", "2222222")]

    escolhidos, sobraram = abrir(fontes, *mudancas, *(mudou(n, str(n) * 7) for n in (4, 5, 6, 7)))

    assert [versao for _, versao, _ in escolhidos] == ["2222222", "1111111", "7777777", "6666666", "5555555"] and sobraram == 1


def test_versao_promovida_no_auxiliar_e_nas_doacoes_entra(fontes):
    mudancas = [promoveu(1, "donation-service", "1111111"), promoveu(2, "aiops-service", "1111111")]

    assert abrir(fontes, *mudancas) == ([(CODIGO, "1111111", False)], 0)


@pytest.mark.parametrize(
    ("arquivos", "em_parte"),
    [
        ({"go.sum": 20000, "main.go": 50}, False),
        ({"main_test.go": 20000, "README.md": 20000, "main.go": 11000}, False),
        ({"docker-compose.yml": 9000, "main.go": 9000}, True),
        ({"main.go": 0}, True),
        ({"foto.md": 0}, False),
    ],
)
def test_visto_em_parte_so_quando_falta_codigo(fontes, arquivos, em_parte):
    lidos = [{"nome": nome, "mais": 1, "menos": 0, "diff": f"+{nome}".ljust(letras, "x")[:letras]} for nome, letras in arquivos.items()]
    fontes.abrir = lambda *_: {"quando": "agora", "titulo": "x", "arquivos": lidos}

    aberto = prs.abrir(fontes, [mudou(1, "1111111")], {}, "", DESDE)["abertos"][0]

    assert aberto["em_parte"] is em_parte and (em_parte or "main.go" not in arquivos or "+main.go" in aberto["linhas"])


def test_arquivo_so_renomeado_nao_conta_como_codigo_que_faltou(fontes):
    fontes.abrir = lambda *_: {"quando": "agora", "titulo": "x", "arquivos": [{"nome": "main.go", "mais": 0, "menos": 0, "diff": ""}]}

    assert prs.abrir(fontes, [mudou(1, "1111111")], {}, "", DESDE)["abertos"][0]["em_parte"] is False


def test_alerta_do_cluster_abre_a_versao_do_caminho_critico(fontes):
    aberto = prs.abrir(fontes, [], {"donation-service": {"versao": "cb0ab43"}, "ngo-service": {"versao": "1111111"}}, "cluster", DESDE)

    assert [(pr["versao"], pr["no_ar"]) for pr in aberto["abertos"]] == [("cb0ab43", True)]


def test_merge_do_auxiliar_nao_vira_carona(fontes):
    do_auxiliar = [mudou(1, "1111111", "feat(aiops-service): x", CODIGO), promoveu(2, "aiops-service", "1111111")]

    escolhidos = abrir(fontes, *do_auxiliar, mudou(3, "2222222", "x", CODIGO), promoveu(4, "donation-service", "2222222"))

    assert escolhidos == ([(CODIGO, "2222222", False)], 0)


VALUES = "apps/donation-service/values-prod.yaml"


def arquivo_do_pr(nome):
    return {"nome": nome, "mais": 1, "menos": 0, "diff": "+x"}


def deploys_as(**minutos):
    return {f"{s}-service": {"versao": "", "deploy": {"quando": QUANDO % m, "versao": ""}} for s, m in minutos.items()}


@pytest.mark.parametrize(
    ("arquivo", "repositorio", "deploys", "chegou"),
    [
        (VALUES, GITOPS, {"donation-service": 27}, 27),
        ("charts/base/templates/deployment.yaml", GITOPS, {"ngo-service": 31, "donation-service": 29}, 29),
        (VALUES, GITOPS, {"donation-service": 5}, None),
        (VALUES, GITOPS, {"donation-service": None}, None),
        (VALUES, GITOPS, {"ngo-service": 27}, None),
        ("platform/observability/loki/values.yaml", GITOPS, {"donation-service": 27}, None),
        (VALUES, IAC, {"donation-service": 27}, None),
    ],
    ids=["chegou", "chart de todos", "deploy antes do merge", "sem deploy na hora", "outro serviço", "fora dos serviços", "outro repositório"],
)
def test_configuracao_chega_com_o_deploy_depois_do_merge(fontes, arquivo, repositorio, deploys, chegou):
    fontes.abrir = lambda *_: {
        "quando": QUANDO % 10,
        "titulo": "feat: x (PR #43)",
        "arquivos": [arquivo_do_pr(nome) for nome in ("README.md", arquivo, "docs/x.md")],
    }
    deployments = {s: {"versao": "cb0ab43", "deploy": m and {"quando": QUANDO % m, "versao": "cb0ab43"}} for s, m in deploys.items()}

    aberto = prs.abrir(fontes, [mudou(10, "1111111", repositorio=repositorio)], deployments, "", DESDE)["abertos"][0]

    assert aberto["no_cluster"] == (QUANDO % chegou if chegou else "")


def test_pr_que_nao_abriu_fica_sem_a_hora_do_cluster(fontes):
    def recusar(*_):
        raise FonteFora("HTTP 403")

    fontes.abrir = recusar

    assert prs.abrir(fontes, [mudou(10, "1111111", repositorio=GITOPS)], deploys_as(donation=27), "", DESDE)["abertos"][0]["no_cluster"] == ""


@pytest.mark.parametrize(
    ("outra", "chegou"),
    [
        (mudou(20, "2222222", "Revert x (PR #49)", GITOPS), ""),
        (promoveu(20, "donation-service", "2222222"), ""),
        (promoveu(20, "ngo-service", "2222222"), QUANDO % 27),
        (mudou(20, "2222222"), QUANDO % 27),
        (mudou(40, "2222222", "x", GITOPS), QUANDO % 27),
    ],
    ids=["reversão", "promoção do serviço", "promoção de outro", "outro repositório", "depois do deploy"],
)
def test_com_outra_mudanca_antes_do_deploy_a_hora_pode_ser_dela(fontes, outra, chegou):
    fontes.abrir = lambda *_: {"quando": QUANDO % 10, "titulo": "x", "arquivos": [arquivo_do_pr(VALUES)]}
    mudancas = [mudou(10, "1111111", repositorio=GITOPS), outra]

    abertos = prs.abrir(fontes, mudancas, deploys_as(donation=27), "donation-service", DESDE)["abertos"]

    assert next(pr for pr in abertos if pr["versao"] == "1111111")["no_cluster"] == chegou


def test_num_pr_de_varios_servicos_vale_a_hora_do_servico_do_alerta(fontes):
    arquivos = [arquivo_do_pr(f"apps/{servico}/values-prod.yaml") for servico in ("ngo-service", "donation-service")]
    fontes.abrir = lambda *_: {"quando": QUANDO % 10, "titulo": "x", "arquivos": arquivos}
    mudancas = [mudou(10, "1111111", repositorio=GITOPS)]

    aberto = prs.abrir(fontes, mudancas, deploys_as(ngo=12, donation=15), "donation-service", DESDE)["abertos"][0]

    assert aberto["no_cluster"] == QUANDO % 15
