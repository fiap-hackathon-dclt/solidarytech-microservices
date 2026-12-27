from concurrent.futures import Future
from threading import Thread


def com_prazo(segundos, fazer):
    """O timeout do urlopen vale por endereço e por leitura. Quem limita o total é esta espera."""
    futuro = Future()

    def rodar():
        try:
            futuro.set_result(fazer())
        except Exception as erro:  # noqa: BLE001 - não some: segue para quem espera
            futuro.set_exception(erro)

    # Com daemon, um pedido preso não segura o fim do serviço.
    Thread(target=rodar, daemon=True).start()
    return futuro.result(segundos)
