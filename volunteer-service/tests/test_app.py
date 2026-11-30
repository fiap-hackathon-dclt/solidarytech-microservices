import pytest
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

VOLUNTEER = {"name": "Ana", "email": "ana@exemplo.org", "ngo_id": 1}
THROTTLED = ClientError(
    {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "limite de leitura"}}, "Scan"
)


def logged_traceback(caplog):
    return any(r.levelname == "ERROR" and r.exc_info for r in caplog.records)


def test_health(client):
    resp = client.get("/health")

    assert resp.status_code == 200
    assert resp.get_json()["service"] == "volunteer-service"


def test_register_volunteer(client, table):
    resp = client.post("/volunteers", json=VOLUNTEER)

    assert resp.status_code == 201
    item = table.put_item.call_args.kwargs["Item"]
    assert item["name"] == "Ana"
    assert item["ngo_id"] == 1
    assert resp.get_json()["volunteer_id"] == item["volunteer_id"]


def test_register_volunteer_stores_ngo_id_as_number(client, table):
    resp = client.post("/volunteers", json={**VOLUNTEER, "ngo_id": "1"})

    assert resp.status_code == 201
    assert table.put_item.call_args.kwargs["Item"]["ngo_id"] == 1


def test_register_volunteer_missing_fields(client, table):
    resp = client.post("/volunteers", json={"name": "Sem ONG"})

    assert resp.status_code == 400
    table.put_item.assert_not_called()


def test_register_volunteer_dynamodb_error(client, table, caplog):
    table.put_item.side_effect = THROTTLED

    resp = client.post("/volunteers", json=VOLUNTEER)

    assert resp.status_code == 500
    assert logged_traceback(caplog)


@pytest.mark.xfail(strict=True, reason="ngo_id em texto deveria dar 400; hoje o int() falha fora do try e responde 500")
def test_register_volunteer_rejects_text_ngo_id(client, table):
    resp = client.post("/volunteers", json={**VOLUNTEER, "ngo_id": "abc"})

    assert resp.status_code == 400


def test_list_volunteers_by_ngo(client, table):
    table.scan.return_value = {"Items": [{"volunteer_id": "v1", "name": "Ana", "ngo_id": 1}]}

    resp = client.get("/volunteers/1")

    assert resp.status_code == 200
    assert resp.get_json()[0]["name"] == "Ana"
    table.scan.assert_called_once_with(FilterExpression=Attr("ngo_id").eq(1))


def test_list_volunteers_without_results(client, table):
    table.scan.return_value = {}

    resp = client.get("/volunteers/1")

    assert resp.status_code == 200
    assert resp.get_json() == []


def test_list_volunteers_dynamodb_error(client, table, caplog):
    table.scan.side_effect = THROTTLED

    resp = client.get("/volunteers/1")

    assert resp.status_code == 500
    assert logged_traceback(caplog)
