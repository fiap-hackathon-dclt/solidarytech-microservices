import logging
import os
import sys

import psycopg2
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from psycopg2.extras import RealDictCursor
from psycopg2.pool import SimpleConnectionPool

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
log = logging.getLogger(__name__)

load_dotenv()

app = Flask(__name__)

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    log.critical("Erro: DATABASE_URL não definida.")
    sys.exit(1)

try:
    # A fábrica fica no pool: passada a cada cursor, ela desfaz a instrumentação e o span do banco some.
    pool = SimpleConnectionPool(1, 10, dsn=DATABASE_URL, cursor_factory=RealDictCursor)
    log.info("Pool de conexões com o PostgreSQL (ngo-service) inicializado.")
except psycopg2.ProgrammingError:
    # O texto deste erro pode trazer a senha.
    log.critical("Erro ao conectar ao PostgreSQL: DATABASE_URL inválida.")
    sys.exit(1)
except psycopg2.Error as e:
    log.critical(f"Erro ao conectar ao PostgreSQL: {e}")
    sys.exit(1)

@app.route('/health')
def health():
    return jsonify({"status": "ok", "service": "ngo-service"})

@app.route('/ngos', methods=['POST'])
def create_ngo():
    data = request.get_json()
    if not data or not all(k in data for k in ('name', 'email', 'cause', 'city')):
        return jsonify({"error": "Campos obrigatórios ausentes"}), 400
    
    conn = pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ngos (name, email, cause, city) VALUES (%s, %s, %s, %s) RETURNING *",
                (data['name'], data['email'], data['cause'], data['city'])
            )
            new_ngo = cur.fetchone()
            conn.commit()
            return jsonify(new_ngo), 201
    except psycopg2.IntegrityError:
        conn.rollback()
        return jsonify({"error": "E-mail já cadastrado"}), 409
    except Exception:
        conn.rollback()
        log.exception("Erro ao criar ONG")
        return jsonify({"error": "Erro interno"}), 500
    finally:
        pool.putconn(conn)

@app.route('/ngos', methods=['GET'])
def get_ngos():
    conn = pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM ngos ORDER BY id DESC")
            return jsonify(cur.fetchall()), 200
    except Exception:
        log.exception("Erro ao buscar ONGs")
        return jsonify({"error": "Erro interno"}), 500
    finally:
        pool.putconn(conn)

@app.route('/ngos/<int:ngo_id>', methods=['GET'])
def get_ngo(ngo_id):
    conn = pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM ngos WHERE id = %s", (ngo_id,))
            ngo = cur.fetchone()
            if ngo is None:
                return jsonify({"error": "ONG não encontrada"}), 404
            return jsonify(ngo), 200
    except Exception:
        log.exception("Erro ao buscar ONG %s", ngo_id)
        return jsonify({"error": "Erro interno"}), 500
    finally:
        pool.putconn(conn)

if __name__ == '__main__':
    port = int(os.getenv("PORT", "8081"))
    app.run(host='0.0.0.0', port=port)