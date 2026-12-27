from dataclasses import dataclass


@dataclass(frozen=True)
class Mensagem:
    id: str
    corpo: str
    recibo: str


class Fila:
    def __init__(self, sqs, url):
        self._sqs = sqs
        self._url = url

    def receber(self):
        resposta = self._sqs.receive_message(QueueUrl=self._url, MaxNumberOfMessages=1, WaitTimeSeconds=20)
        for m in resposta.get("Messages", []):
            return Mensagem(id=m["MessageId"], corpo=m["Body"], recibo=m["ReceiptHandle"])
        return None

    def apagar(self, mensagem):
        self._sqs.delete_message(QueueUrl=self._url, ReceiptHandle=mensagem.recibo)
