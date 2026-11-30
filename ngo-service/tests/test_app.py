import psycopg2

NGO = {"id": 7, "name": "Educa Mais", "email": "info@educamais.org", "cause": "Educação", "city": "São Paulo"}
NEW_NGO = {k: NGO[k] for k in ("name", "email", "cause", "city")}


def logged_traceback(caplog):
    return any(r.levelname == "ERROR" and r.exc_info for r in caplog.records)


def test_health(client):
    resp = client.get("/health")

    assert resp.status_code == 200
    assert resp.get_json()["service"] == "ngo-service"


def test_create_ngo(client, db):
    db.cursor.fetchone.return_value = NGO

    resp = client.post("/ngos", json=NEW_NGO)

    assert resp.status_code == 201
    assert resp.get_json() == NGO
    db.conn.commit.assert_called_once()
    db.pool.putconn.assert_called_once_with(db.conn)


def test_create_ngo_missing_fields(client, db):
    resp = client.post("/ngos", json={"name": "Sem e-mail"})

    assert resp.status_code == 400
    db.pool.getconn.assert_not_called()


def test_create_ngo_duplicate_email(client, db):
    db.cursor.execute.side_effect = psycopg2.IntegrityError("e-mail duplicado")

    resp = client.post("/ngos", json=NEW_NGO)

    assert resp.status_code == 409
    db.conn.rollback.assert_called_once()
    db.pool.putconn.assert_called_once_with(db.conn)


def test_create_ngo_database_error(client, db, caplog):
    db.cursor.execute.side_effect = psycopg2.OperationalError("conexão perdida")

    resp = client.post("/ngos", json=NEW_NGO)

    assert resp.status_code == 500
    assert resp.get_json() == {"error": "Erro interno"}
    db.conn.rollback.assert_called_once()
    db.pool.putconn.assert_called_once_with(db.conn)
    assert logged_traceback(caplog)


def test_list_ngos(client, db):
    db.cursor.fetchall.return_value = [NGO]

    resp = client.get("/ngos")

    assert resp.status_code == 200
    assert resp.get_json() == [NGO]


def test_get_ngo(client, db):
    db.cursor.fetchone.return_value = NGO

    resp = client.get("/ngos/7")

    assert resp.status_code == 200
    assert resp.get_json()["cause"] == "Educação"
    db.cursor.execute.assert_called_once_with("SELECT * FROM ngos WHERE id = %s", (7,))


def test_get_ngo_not_found(client, db):
    db.cursor.fetchone.return_value = None

    resp = client.get("/ngos/999")

    assert resp.status_code == 404
    db.pool.putconn.assert_called_once_with(db.conn)


def test_get_ngo_database_error(client, db, caplog):
    db.cursor.execute.side_effect = psycopg2.OperationalError("conexão perdida")

    resp = client.get("/ngos/7")

    assert resp.status_code == 500
    db.pool.putconn.assert_called_once_with(db.conn)
    assert logged_traceback(caplog)
