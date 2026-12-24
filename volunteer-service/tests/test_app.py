import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

VOLUNTEER = {"name": "Ana", "email": "ana@exemplo.org", "ngo_id": 1}
THROTTLED = ClientError(
    {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "limite de leitura"}}, "Query"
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


@pytest.mark.parametrize("ngo_id", ["abc", None])
def test_register_volunteer_rejects_invalid_ngo_id(client, table, ngo_id):
    resp = client.post("/volunteers", json={**VOLUNTEER, "ngo_id": ngo_id})

    assert resp.status_code == 400
    table.put_item.assert_not_called()


def test_list_volunteers_by_ngo(client, table):
    table.query.return_value = {"Items": [{"volunteer_id": "v1", "name": "Ana", "ngo_id": 1}]}

    resp = client.get("/volunteers/1")

    assert resp.status_code == 200
    assert resp.get_json()[0]["name"] == "Ana"
    table.query.assert_called_once_with(IndexName="ngo_id-index", KeyConditionExpression=Key("ngo_id").eq(1))


def test_list_volunteers_reads_every_page(client, table):
    next_page = {"volunteer_id": "v1", "ngo_id": 1}
    table.query.side_effect = [
        {"Items": [{"name": "Ana"}], "LastEvaluatedKey": next_page},
        {"Items": [{"name": "Bia"}]},
    ]

    resp = client.get("/volunteers/1")

    assert resp.status_code == 200
    assert [v["name"] for v in resp.get_json()] == ["Ana", "Bia"]
    assert table.query.call_args.kwargs["ExclusiveStartKey"] == next_page


def test_list_volunteers_without_results(client, table):
    table.query.return_value = {"Items": []}

    resp = client.get("/volunteers/1")

    assert resp.status_code == 200
    assert resp.get_json() == []


def test_list_volunteers_dynamodb_error(client, table, caplog):
    table.query.side_effect = THROTTLED

    resp = client.get("/volunteers/1")

    assert resp.status_code == 500
    assert logged_traceback(caplog)
