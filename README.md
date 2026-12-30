# solidarytech-microservices

Os microsserviços da **SolidaryTech**, a plataforma que conecta ONGs, doadores e voluntários, no Hackathon da Fase 5 da POSTECH FIAP (DevOps/SRE).

O código de partida é o fornecido pelo curso em [`dougls/hackathon-DCLT`](https://github.com/dougls/hackathon-DCLT), com três serviços. A partir dele, cada serviço ganhou Dockerfile e roda localmente em docker-compose, e um quarto serviço, o `analytics-service`, foi criado nesta fase. Cada serviço tem esteira própria, do teste ao deploy; a instrumentação vem a seguir. A visão geral do projeto, a equipe e o mapa dos repositórios estão no [perfil da organização](https://github.com/fiap-hackathon-dclt).

## Os serviços

| Serviço | Stack | Estado | Porta | Responsabilidade |
|---|---|---|---|---|
| [`ngo-service`](ngo-service/) | Python · Flask | PostgreSQL | `8081` | Cadastro e gestão das ONGs parceiras |
| [`donation-service`](donation-service/) | Go | PostgreSQL · SQS | `8082` | Processamento das doações e publicação de eventos na fila |
| [`volunteer-service`](volunteer-service/) | Python · Flask | DynamoDB | `8083` | Cadastro de voluntários por ONG |
| [`analytics-service`](analytics-service/) | Go | SQS · DynamoDB | `8084` | Consome a fila de doações e soma a arrecadação por ONG, causa e dia |
| [`aiops-service`](aiops-service/) | Python | SQS · DynamoDB | nenhuma | Recebe um alerta grave, reúne os fatos, investiga com IA e manda no Slack a hipótese com as evidências |

O **`donation-service` é o caminho crítico** da plataforma: é onde estão os SLOs, o error budget e o RPO do plano de continuidade, e é ele que recebe prioridade em toda decisão de arquitetura.

O **`analytics-service` fica fora do caminho crítico**: lê os eventos depois que a doação já foi gravada e respondida. Se ele parar, as doações continuam, e os eventos esperam na fila. As decisões que o desenharam estão nas [ADRs 0009 a 0017](https://github.com/fiap-hackathon-dclt/.github/tree/main/docs/decisoes).

O **`aiops-service` não é uma API**: ele nasce com um alerta, trabalha e termina. É um auxiliar do analista, e não decide nada. As decisões estão nas [ADRs 0098 a 0107](https://github.com/fiap-hackathon-dclt/.github/tree/main/docs/decisoes). No cluster, o KEDA cria um pod por alerta ([`solidarytech-gitops`](https://github.com/fiap-hackathon-dclt/solidarytech-gitops)); sem alerta, não há pod. Ele fica fora do `docker compose`.

### Como o `aiops-service` investiga

```
alerta → fatos e PRs, pelo código → a IA pede consultas, e o código as faz → 1 mensagem no Slack
```

A IA não acessa nada: ela pede, e o código decide se faz. São sete consultas, todas de leitura:

| Consulta | O que a IA escolhe | O que o código garante |
|---|---|---|
| Métricas, no Thanos | A consulta PromQL inteira | Tem de citar o nome da métrica, ou o namespace `solidarytech`. Voltam até 20 séries |
| Logs, no Loki | Serviço, período, palavra e só erros ou tudo | Só os nossos quatro serviços, até 1 dia e 1.000 linhas |
| Traces, no Datadog | Serviço, período e só os pedidos com falha ou todos | Só os nossos quatro serviços, até 1 dia e 3 traces. Só os campos listados: o IP e a cidade de quem chamou nunca saem |
| Cluster | Deployments, pods ou eventos | Só o namespace `solidarytech`, e só os campos listados: variável de ambiente nunca sai |
| Mudanças, no GitHub | Repositório, commit e arquivo | Só `solidarytech-gitops`, `solidarytech-iac` e este, e só o que está na `main`. O e-mail de quem fez o commit nunca sai |
| Mudanças, na AWS | O código de uma mudança que está nos fatos | Só o que o CloudTrail guardou. O nome de uma pessoa vira `[usuário]`, e um IP público, `[ip]` |
| Banco ou fila, na AWS | Um dos dois bancos ou das duas filas, e o período | Só esses quatro, até 1 dia. São medidas, nunca o conteúdo |

O GitHub é lido sem senha, porque os repositórios são públicos. Nesse modo ele aceita 60 pedidos por hora: cada análise gasta de 4 a 10, e cada mudança que a IA abre, mais 2. Se acabarem na coleta dos fatos, a mensagem avisa.

Mudança é o que mais causa falha, e por isso **toda análise avalia os PRs recentes**. O código abre até 6 antes de chamar a IA, e ela dá um parecer de cada um: causa, sem relação ou não dá para dizer.

- **Quais:** até 5. Primeiro, os que entraram desde 1 h antes do alerta. As vagas que sobram ficam com os dos últimos 7 dias, porque uma piora lenta pode vir de dias atrás; desses, os só de documentação e os do próprio `aiops-service` ficam de fora. Em cada grupo, os do serviço do alerta vêm na frente, do mais novo ao mais antigo. A mensagem diz quantos da última hora ficaram de fora
- **A versão que esse serviço está rodando,** mesmo antiga: ligar uma opção hoje pode acordar um defeito de dias atrás. Se o alerta é do cluster inteiro, vale a do `donation-service`
- **Código dos serviços:** só conta quando chega ao cluster, promovido no `solidarytech-gitops` ou de carona na promoção de um PR mais novo. As promoções do próprio `aiops-service` ficam de fora
- **PR grande:** a IA recebe até 12.000 letras de cada um, com o código antes dos testes e da documentação. Se faltou código, ele sai como "visto em parte"
- **As marcas:** "entrou às" é a hora em que o PR entrou na `main` ou, no código dos serviços, a da promoção. "No ar" é a versão que está no cluster, e "no cluster às" é a hora em que a mudança chegou aos pods. Na lista de PRs, só a versão do serviço do alerta leva "no ar", sem hora. Na lista de mudanças, a versão promovida sai com a hora, ou só com "no ar" se outra mudança do `solidarytech-gitops` entrou no meio. Sem marca, o código não conseguiu afirmar, e isso não quer dizer que a mudança não chegou
- **Se ela esquecer um,** o código cobra uma vez. O que ficar sem parecer sai com o link, como "sem análise"

Da AWS, o código pergunta três coisas antes de chamar a IA ([ADR 0107](https://github.com/fiap-hackathon-dclt/.github/blob/main/docs/decisoes/0107-a-ia-le-a-aws-pela-role-do-pod.md)): o que mudou desde 1 h antes do alerta, o estado dos bancos e as medidas dos bancos e das filas. O CloudTrail pode levar cerca de 5 min para mostrar uma mudança.

Na lista de mudanças:

- **O que uma pessoa ou uma role de fora fez sempre aparece,** mesmo com a lista cheia. É o que ninguém mais registra
- **Os controladores do cluster viram uma linha só,** com o total e quantas falharam
- **Ficam de fora** os logins no console e a rotina da própria AWS, do Karpenter, dos nós e da esteira dos serviços. Um Karpenter sem permissão, por exemplo, não aparece aqui

Um banco ou uma fila só aparece na mensagem quando passa do limite. Vale o pior valor desde o começo do alerta, e não só o de agora. O que ficou sem medida sai em "Não consegui ver":

| O que o código olha | Vira problema quando |
|---|---|
| Estado do banco | Não é `available` nem `backing-up` |
| CPU do banco | Chega a 80% |
| Conexões do banco | Chegam a 60. O teto é de no máximo 112 |
| Disco livre do banco | Fica abaixo de 2 GB |
| Fila de doações | A mensagem mais antiga espera há mais de 1 min |
| Fila de falhas | Chega qualquer mensagem nova |

Os limites de cada análise ([ADR 0103](https://github.com/fiap-hackathon-dclt/.github/blob/main/docs/decisoes/0103-os-guardrails-da-ia-ficam-no-codigo.md)):

- **15 consultas e 5 min.** O último minuto fica guardado para a conclusão
- **4.000 letras por consulta,** com aviso à IA quando algo é cortado
- **Senha, token e chave,** nos formatos conhecidos, viram `[segredo]` antes de chegar à IA. **E-mail** vira `[e-mail]` antes do Slack e da tabela
- **A recomendação é um palpite, e não a resposta.** Ela só sai com confiança alta ou média, depois do que confirmar, em duas partes: o que fazer agora, como reverter um PR, e o que corrigir depois, com calma
- **O código descarta a recomendação** com comando ou link, que cite um PR fora dos fatos ou que mande reverter, no campo próprio ou no texto, um PR que a IA não apontou como causa. O nome e o link do PR a reverter são escritos pelo código
- **A partir de US$ 4 gastos,** cada mensagem traz um aviso. O total fica na tabela `SolidaryTechAIOps`

A mensagem traz uma linha por assunto. Os avisos do cluster e a lista de mudanças só viram um resumo quando a IA diz que é alarme falso e o código também não vê problema. Dos PRs analisados, só sai descrito o que é causa ou pode ser: os outros viram uma contagem. As evidências saem com uma hipótese. Na tabela `SolidaryTechAIOps`, o parecer de cada PR fica 1 ano, e cada passo da análise, 30 dias.

Se a IA falhar, faltar a chave ou estourar o tempo, a mensagem sai só com os fatos e diz o motivo.

## API

| Serviço | Método e rota | Faz |
|---|---|---|
| todos | `GET /health` | Responde `{"status":"ok"}` com o nome do serviço. No `analytics-service`, responde `503` se o laço de consumo da fila parar |
| `ngo-service` | `POST /ngos` | Cadastra uma ONG: `name`, `email`, `cause`, `city`. E-mail repetido responde `409` |
| `ngo-service` | `GET /ngos` | Lista as ONGs |
| `ngo-service` | `GET /ngos/<id>` | Busca uma ONG. Inexistente responde `404` |
| `donation-service` | `POST /donations` | Registra uma doação: `ngo_id`, `amount`, `donor_name`. Publica o evento na fila SQS, se configurada |
| `donation-service` | `GET /donations?before=<id>` | Lista as 50 doações mais recentes. Com `before`, as 50 anteriores àquele id. Se houver mais, o cabeçalho `Link` traz o endereço da próxima página; `before` inválido responde `400` ([ADR 0077](https://github.com/fiap-hackathon-dclt/.github/blob/main/docs/decisoes/0077-get-donations-paginado-por-marcador.md)) |
| `donation-service` | `GET /donations/health` | Diz se dá para doar: `200` com o banco respondendo, `503` em até 2 s se ele não responder. Só para a sonda externa; o Kubernetes e o ALB usam o `/health` ([ADR 0063](https://github.com/fiap-hackathon-dclt/.github/blob/main/docs/decisoes/0063-health-check-pelo-blackbox-numa-rota-de-dependencias.md)) |
| `volunteer-service` | `POST /volunteers` | Cadastra um voluntário: `name`, `email`, `ngo_id` |
| `volunteer-service` | `GET /volunteers/<ngo_id>` | Lista os voluntários de uma ONG |
| `analytics-service` | `GET /totais/causas?dia=AAAA-MM-DD` | Ranking das causas no dia, por valor arrecadado. Sem `dia`, usa o dia de hoje em Brasília |
| `analytics-service` | `GET /totais/ongs/<id>` | Arrecadação de uma ONG, dia a dia |

## Como isto chega à produção

Ninguém vai fazer deploy daqui. O caminho previsto é sempre o mesmo:

```
merge na main deste repositório
  → CI do serviço alterado: testes, lint, SAST, SCA, build e scan da imagem
  → imagem publicada no ECR, com o SHA do commit como tag
  → CD grava a nova tag no solidarytech-gitops
  → Argo CD sincroniza o cluster
```

Cada serviço tem esteira própria, disparada só quando o diretório dele muda. Os workflows vêm do [`reusable-workflows`](https://github.com/fiap-hackathon-dclt/reusable-workflows).

A imagem só é publicada no push para a `main`. Em pull request, ela é construída e escaneada, mas não sai do runner. Para publicar, a esteira assume por OIDC a role `solidarytech-ci-microservices`, cujo ARN está na variable `AWS_ROLE_ARN` deste repositório. A role, a variable e os repositórios ECR são criados pela stage `foundation` do [`solidarytech-iac`](https://github.com/fiap-hackathon-dclt/solidarytech-iac/tree/main/foundation); nada disso é configurado à mão.

Com a imagem publicada, o job `cd` do mesmo workflow grava a tag nova em `apps/<serviço>/values-prod.yaml` do [`solidarytech-gitops`](https://github.com/fiap-hackathon-dclt/solidarytech-gitops), e o Argo CD sincroniza. O job usa a mesma role, que lê no SSM a deploy key do repositório GitOps, e a variable `ECR_REGISTRY`, também gravada pela `foundation` ([ADR 0035](https://github.com/fiap-hackathon-dclt/.github/blob/main/docs/decisoes/0035-cd-automatico-com-deploy-key-no-ssm.md)). Se outro serviço gravar no mesmo minuto, o push tenta de novo, até 3 vezes. Em pull request, o job `cd` aparece como pulado.

---

## Executando localmente

Só é preciso Docker. Não há conta na AWS nem configuração manual:

```bash
docker compose up --build
```

| Serviço | URL |
|---|---|
| `ngo-service` | http://localhost:8081 |
| `donation-service` | http://localhost:8082 |
| `volunteer-service` | http://localhost:8083 |
| `analytics-service` | http://localhost:8084 |

O compose sobe, junto dos serviços:

| Peça | Papel |
|---|---|
| PostgreSQL | Os bancos `ngo_db` e `donation_db`, criados pelos `db/init.sql` dos serviços |
| DynamoDB Local | Emulador do DynamoDB, em memória, com as tabelas `SolidaryTechVolunteers` (com o índice `ngo_id-index`) e `SolidaryTechAnalytics` (com TTL em `expira_em`) |
| ElasticMQ | Emulador do SQS, com a fila `solidary-donations` |
| OTel Collector | Recebe traces, métricas e logs dos serviços e imprime no próprio log: `docker compose logs -f otel-collector`. Mesma versão do cluster ([ADR 0046](https://github.com/fiap-hackathon-dclt/.github/blob/main/docs/decisoes/0046-instrumentacao-dos-servicos.md)) |

Os serviços falam com os emuladores pelas variáveis `AWS_ENDPOINT_URL_SQS` e `AWS_ENDPOINT_URL_DYNAMODB`, que os SDKs da AWS leem sozinhos. Em produção elas não existem, e o mesmo código fala com a AWS. O motivo da escolha está na [ADR 0008](https://github.com/fiap-hackathon-dclt/.github/blob/main/docs/decisoes/0008-ambiente-local-com-emuladores.md).

O ambiente é efêmero: `docker compose down -v` apaga tudo, e a próxima subida começa limpa.

### Inspecionando a fila e a tabela

A AWS CLI roda num contêiner, na rede do compose:

```bash
docker run --rm --network solidarytech_default \
  -e AWS_REGION=us-east-1 -e AWS_ACCESS_KEY_ID=local -e AWS_SECRET_ACCESS_KEY=local \
  amazon/aws-cli:2.42.3 sqs receive-message \
  --endpoint-url http://elasticmq:9324 \
  --queue-url http://elasticmq:9324/000000000000/solidary-donations
```

Para as tabelas: `dynamodb scan --table-name SolidaryTechVolunteers --endpoint-url http://dynamodb:8000`, e o mesmo com `SolidaryTechAnalytics`.

### Variáveis de ambiente

| Serviço | Variável | Obrigatória |
|---|---|---|
| `ngo-service` | `DATABASE_URL` | sim |
| `donation-service` | `PORT` | não; padrão `8082` |
| `donation-service` | `DATABASE_URL` | sim |
| `donation-service` | `AWS_REGION`, `AWS_SQS_URL` | não; sem as duas, o serviço não publica eventos |
| `donation-service` | `BLOCK_DUPLICATES` | não; desligada por padrão. Com `true`, recusa a doação repetida |
| `volunteer-service` | `AWS_DYNAMODB_TABLE` | sim |
| `volunteer-service` | `AWS_REGION` | não; padrão `us-east-1` |
| `analytics-service` | `PORT` | não; padrão `8084` |
| `analytics-service` | `AWS_REGION`, `AWS_SQS_URL`, `AWS_DYNAMODB_TABLE`, `NGO_SERVICE_URL` | sim; sem qualquer uma, o serviço não sobe e diz qual falta |
| `aiops-service` | `AWS_SQS_URL`, `AWS_DYNAMODB_TABLE`, `SLACK_WEBHOOK_URL`, `THANOS_URL`, `LOKI_URL` | sim; sem qualquer uma, o serviço não sobe e diz qual falta |
| `aiops-service` | `AWS_REGION`, `KUBERNETES_URL` | não; padrões `us-east-1` e o endereço do cluster onde ele roda |
| `aiops-service` | `DD_API_KEY`, `DD_APP_KEY`, `DD_SITE` | não; sem as chaves, a análise sai sem os traces e avisa. A `DD_APP_KEY` é a que só lê traces ([ADR 0105](https://github.com/fiap-hackathon-dclt/.github/blob/main/docs/decisoes/0105-a-ia-le-os-traces-pela-api-do-datadog.md)). O site padrão é `datadoghq.com` |
| `aiops-service` | `GITHUB_URL` | não; padrão `https://api.github.com/repos/fiap-hackathon-dclt`, a organização onde estão os repositórios lidos |
| `aiops-service` | `OPENAI_API_KEY` | não; sem ela, a mensagem sai só com os fatos |
| `aiops-service` | `OPENAI_MODEL`, `OPENAI_ESFORCO`, `OPENAI_URL` | não; padrões `gpt-6-luna`, `medium` e `https://api.openai.com/v1` |
| `aiops-service` | `OPENAI_PRECOS` | não; padrão com os preços do `gpt-6-luna`, em US$ por milhão de tokens. Muda junto com o modelo: errado, a IA fica desligada |
| `aiops-service` | `IA_MAX_CONSULTAS`, `IA_TEMPO_LIMITE_S`, `IA_AVISO_USD` | não; padrões `15`, `300` e `4`. O tempo tem de ficar bem abaixo dos 480 s em que o Job é encerrado |
