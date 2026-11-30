import os
from unittest.mock import MagicMock

import pytest

# O boto3 só fala com a AWS quando a tabela é usada; importar o app não faz chamada de rede.
os.environ.setdefault("AWS_DYNAMODB_TABLE", "SolidaryTechVolunteers")
os.environ.setdefault("AWS_REGION", "us-east-1")
# Um AWS_PROFILE inexistente na máquina de quem roda faria o app encerrar no import.
os.environ.pop("AWS_PROFILE", None)
import app as volunteer_app


@pytest.fixture
def table(monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr(volunteer_app, "table", fake)
    return fake


@pytest.fixture
def client():
    return volunteer_app.app.test_client()
