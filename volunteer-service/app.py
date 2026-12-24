import logging
import os
import sys
import time
import uuid

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError
from dotenv import load_dotenv
from flask import Flask, jsonify, request

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
log = logging.getLogger(__name__)

load_dotenv()

app = Flask(__name__)

AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
DYNAMODB_TABLE = os.getenv("AWS_DYNAMODB_TABLE")

if not DYNAMODB_TABLE:
    log.critical("Erro: AWS_DYNAMODB_TABLE não definida.")
    sys.exit(1)

try:
    dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
    table = dynamodb.Table(DYNAMODB_TABLE)
    log.info(f"Conectado à tabela DynamoDB: {DYNAMODB_TABLE}")
except BotoCoreError as e:
    log.critical(f"Falha ao conectar no DynamoDB: {e}")
    sys.exit(1)

@app.route('/health')
def health():
    return jsonify({"status": "ok", "service": "volunteer-service"})

@app.route('/volunteers', methods=['POST'])
def register_volunteer():
    data = request.get_json()
    if not data or not all(k in data for k in ('name', 'email', 'ngo_id')):
        return jsonify({"error": "Campos obrigatórios ausentes"}), 400

    try:
        ngo_id = int(data['ngo_id'])
    except (TypeError, ValueError):
        return jsonify({"error": "ngo_id deve ser numérico"}), 400

    volunteer_id = str(uuid.uuid4())
    item = {
        'volunteer_id': volunteer_id,
        'name': data['name'],
        'email': data['email'],
        'ngo_id': ngo_id,
        'registered_at': str(int(time.time()))
    }
    
    try:
        table.put_item(Item=item)
        return jsonify(item), 201
    except Exception:
        log.exception("Erro ao salvar voluntário no DynamoDB")
        return jsonify({"error": "Erro interno ao processar dados"}), 500

@app.route('/volunteers/<int:ngo_id>', methods=['GET'])
def get_volunteers_by_ngo(ngo_id):
    query = {'IndexName': 'ngo_id-index', 'KeyConditionExpression': Key('ngo_id').eq(ngo_id)}
    volunteers = []
    try:
        # O DynamoDB devolve até 1 MB por vez: sem pedir o resto, a lista vem incompleta (desafio 0043).
        while True:
            page = table.query(**query)
            volunteers.extend(page['Items'])
            if 'LastEvaluatedKey' not in page:
                return jsonify(volunteers), 200
            query['ExclusiveStartKey'] = page['LastEvaluatedKey']
    except Exception:
        log.exception("Erro ao buscar dados no DynamoDB")
        return jsonify({"error": "Erro interno"}), 500

if __name__ == '__main__':
    port = int(os.getenv("PORT", "8083"))
    app.run(host='0.0.0.0', port=port)