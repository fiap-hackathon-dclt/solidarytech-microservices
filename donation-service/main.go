package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/sqs"
	"github.com/exaring/otelpgx"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
	"github.com/joho/godotenv"
	"go.opentelemetry.io/contrib/instrumentation/github.com/aws/aws-sdk-go-v2/otelaws"
	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
)

// Menor que o tempo limite da sonda: a resposta é um 503, e não uma conexão cortada.
const healthTimeout = 2 * time.Second

// Teto da listagem: sem ele, cada GET lê a tabela inteira (desafio 0032).
const pageSize = 50

type Donation struct {
	ID        int       `json:"id"`
	NgoID     int       `json:"ngo_id"`
	Amount    float64   `json:"amount"`
	DonorName string    `json:"donor_name"`
	Message   string    `json:"message"`
	Status    string    `json:"status"`
	CreatedAt time.Time `json:"created_at"`
}

type App struct {
	DB          *sql.DB
	SqsClient   *sqs.Client
	SqsQueueURL string
	Duplicates  *duplicateGuard
}

func main() {
	_ = godotenv.Load()

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	shutdownOTel, err := setupOTel(ctx)
	if err != nil {
		slog.Error("Erro ao iniciar o OpenTelemetry", "erro", err)
		os.Exit(1)
	}
	setupLogger()

	port := os.Getenv("PORT")
	if port == "" {
		port = "8082"
	}

	dbURL := os.Getenv("DATABASE_URL")
	if dbURL == "" {
		slog.Error("DATABASE_URL é obrigatória")
		os.Exit(1)
	}

	db, err := openDB(dbURL)
	if err != nil {
		slog.Error("Erro ao abrir conexão com o banco de dados", "erro", err)
		os.Exit(1)
	}
	if err := db.PingContext(ctx); err != nil {
		slog.Error("Erro ao conectar ao banco de dados", "erro", err)
		os.Exit(1)
	}
	slog.Info("Conectado ao PostgreSQL (donation-service).")

	var sqsClient *sqs.Client
	queueURL := os.Getenv("AWS_SQS_URL")
	region := os.Getenv("AWS_REGION")
	if queueURL != "" && region != "" {
		cfg, err := config.LoadDefaultConfig(ctx, config.WithRegion(region))
		if err != nil {
			slog.Error("Erro ao carregar configuração AWS", "erro", err)
			os.Exit(1)
		}
		otelaws.AppendMiddlewares(&cfg.APIOptions)
		sqsClient = sqs.NewFromConfig(cfg)
		slog.Info("Integração com AWS SQS ativada.")
	}

	app := &App{DB: db, SqsClient: sqsClient, SqsQueueURL: queueURL, Duplicates: guardFromEnv()}

	mux := http.NewServeMux()
	mux.HandleFunc("/health", app.HealthHandler)
	mux.HandleFunc("/donations/health", app.DonationHealthHandler)
	mux.HandleFunc("/donations", app.DonationHandler)

	srv := &http.Server{
		Addr:              ":" + port,
		Handler:           instrument(mux),
		ReadHeaderTimeout: 10 * time.Second,
	}
	go func() {
		slog.Info("donation-service rodando", "porta", port)
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			slog.Error("Servidor encerrou com erro", "erro", err)
			os.Exit(1)
		}
	}()

	// Desligamento gracioso (ADR 0048): primeiro as requisições em andamento, depois a telemetria pendente.
	<-ctx.Done()
	slog.Info("Encerrando o donation-service")
	srvCtx, cancelSrv := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancelSrv()
	if err := srv.Shutdown(srvCtx); err != nil {
		slog.Error("Erro ao encerrar o servidor", "erro", err)
	}
	otelCtx, cancelOTel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancelOTel()
	if err := shutdownOTel(otelCtx); err != nil {
		slog.Error("Erro ao enviar a telemetria pendente", "erro", err)
	}
}

// openDB abre o banco pelo pgx com o tracer do OpenTelemetry, sem os parâmetros das consultas nos spans.
func openDB(dsn string) (*sql.DB, error) {
	cfg, err := pgx.ParseConfig(dsn)
	if err != nil {
		return nil, err
	}
	// O prefixo separa a consulta ("query INSERT") da preparação ("prepare INSERT"), que viria com o mesmo nome.
	cfg.Tracer = otelpgx.NewTracer(otelpgx.WithQuerySpanNamePrefix())
	return stdlib.OpenDB(*cfg), nil
}

// instrument cria um span por requisição, nomeado pela rota e com o http.route, e deixa os health checks de fora.
func instrument(mux *http.ServeMux) http.Handler {
	return otelhttp.NewHandler(otelhttp.RouteMiddleware(mux), "",
		otelhttp.WithRouteTracking(),
		otelhttp.WithFilter(func(r *http.Request) bool {
			return r.URL.Path != "/health" && r.URL.Path != "/donations/health"
		}),
	)
}

func (a *App) HealthHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	if _, err := w.Write([]byte(`{"status":"ok","service":"donation-service"}`)); err != nil {
		slog.ErrorContext(r.Context(), "Erro ao escrever a resposta", "erro", err)
	}
}

// DonationHealthHandler diz se dá para doar agora: 503 quando o banco não responde. Só para a sonda (ADR 0063).
func (a *App) DonationHealthHandler(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), healthTimeout)
	defer cancel()

	status, body := http.StatusOK, `{"status":"ok","database":"ok"}`
	if err := a.DB.PingContext(ctx); err != nil {
		slog.ErrorContext(ctx, "O banco de dados não respondeu à sonda", "erro", err)
		status, body = http.StatusServiceUnavailable, `{"status":"fail","database":"fail"}`
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	if _, err := w.Write([]byte(body)); err != nil {
		slog.ErrorContext(ctx, "Erro ao escrever a resposta", "erro", err)
	}
}

// parseBefore lê o marcador da página. Sem ele, a lista começa na doação mais recente.
func parseBefore(rawQuery string) (int32, error) {
	query, err := url.ParseQuery(rawQuery)
	if err != nil {
		return 0, err
	}
	if !query.Has("before") {
		return math.MaxInt32, nil
	}
	// 32 bits, como a coluna id: um número maior passaria daqui e viraria 500 no banco.
	id, err := strconv.ParseInt(query.Get("before"), 10, 32)
	if err != nil {
		return 0, err
	}
	if id < 1 {
		return 0, errors.New("o marcador deve ser maior que zero")
	}
	return int32(id), nil
}

// save grava a doação e preenche o que o banco devolve.
func (a *App) save(ctx context.Context, d *Donation) error {
	if a.Duplicates != nil {
		if err := a.Duplicates.check(*d); err != nil {
			return err
		}
	}
	return a.DB.QueryRowContext(ctx,
		"INSERT INTO donations (ngo_id, amount, donor_name, message, status) VALUES ($1, $2, $3, $4, $5) RETURNING id, amount, created_at",
		d.NgoID, d.Amount, d.DonorName, d.Message, d.Status,
	).Scan(&d.ID, &d.Amount, &d.CreatedAt)
}

func (a *App) DonationHandler(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	w.Header().Set("Content-Type", "application/json")

	if r.Method == http.MethodPost {
		var d Donation
		if err := json.NewDecoder(r.Body).Decode(&d); err != nil {
			http.Error(w, `{"error":"Payload inválido"}`, http.StatusBadRequest)
			return
		}

		d.Status = "APPROVED" // Simulação de gateway de pagamento
		if err := a.save(ctx, &d); err != nil {
			slog.ErrorContext(ctx, "Erro ao salvar doação", "erro", err)
			http.Error(w, `{"error":"Erro interno"}`, http.StatusInternalServerError)
			return
		}

		// Sem o cancelamento da requisição: o envio continua depois da resposta, ainda dentro do trace (ADR 0048).
		if a.SqsClient != nil {
			go a.sendNotificationEvent(context.WithoutCancel(ctx), d)
		}

		w.WriteHeader(http.StatusCreated)
		if err := json.NewEncoder(w).Encode(d); err != nil {
			slog.ErrorContext(ctx, "Erro ao escrever a resposta", "erro", err)
		}
		return
	}

	if r.Method == http.MethodGet {
		before, err := parseBefore(r.URL.RawQuery)
		if err != nil {
			http.Error(w, `{"error":"before deve ser o id de uma doação"}`, http.StatusBadRequest)
			return
		}

		// Uma além da página: se ela vier, existe próxima.
		rows, err := a.DB.QueryContext(ctx,
			"SELECT id, ngo_id, amount, donor_name, message, status, created_at FROM donations WHERE id < $1 ORDER BY id DESC LIMIT $2",
			before, pageSize+1,
		)
		if err != nil {
			slog.ErrorContext(ctx, "Erro ao listar doações", "erro", err)
			http.Error(w, `{"error":"Erro interno"}`, http.StatusInternalServerError)
			return
		}
		defer func() {
			if err := rows.Close(); err != nil {
				slog.ErrorContext(ctx, "Erro ao fechar a consulta de doações", "erro", err)
			}
		}()

		donations := []Donation{}
		for rows.Next() {
			var d Donation
			if err := rows.Scan(&d.ID, &d.NgoID, &d.Amount, &d.DonorName, &d.Message, &d.Status, &d.CreatedAt); err != nil {
				slog.ErrorContext(ctx, "Erro ao ler doação", "erro", err)
				http.Error(w, `{"error":"Erro interno"}`, http.StatusInternalServerError)
				return
			}
			donations = append(donations, d)
		}
		if err := rows.Err(); err != nil {
			slog.ErrorContext(ctx, "Erro ao percorrer as doações", "erro", err)
			http.Error(w, `{"error":"Erro interno"}`, http.StatusInternalServerError)
			return
		}

		if len(donations) > pageSize {
			donations = donations[:pageSize]
			w.Header().Set("Link", fmt.Sprintf(`</donations?before=%d>; rel="next"`, donations[pageSize-1].ID))
		}

		if err := json.NewEncoder(w).Encode(donations); err != nil {
			slog.ErrorContext(ctx, "Erro ao escrever a resposta", "erro", err)
		}
		return
	}

	http.Error(w, `{"error":"Método não permitido"}`, http.StatusMethodNotAllowed)
}
