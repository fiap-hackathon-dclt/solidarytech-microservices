package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"sort"
	"strings"
	"syscall"
	"time"

	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/sqs"
	"go.opentelemetry.io/contrib/instrumentation/github.com/aws/aws-sdk-go-v2/otelaws"
	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	"go.opentelemetry.io/otel"
)

type Config struct {
	Port        string
	Region      string
	QueueURL    string
	Table       string
	NGOURL      string
	KnownCauses []string
}

func main() {
	os.Exit(run())
}

func run() int {
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stdout, nil)))

	cfg, err := loadConfig()
	if err != nil {
		slog.Error("configuração inválida", "erro", err)
		return 1
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()

	shutdownOTel, err := setupOTel(ctx)
	if err != nil {
		slog.Error("erro ao iniciar o OpenTelemetry", "erro", err)
		return 1
	}
	setupLogger()

	metrics, err := NewMetrics(otel.Meter(serviceName), cfg.KnownCauses)
	if err != nil {
		slog.Error("erro ao criar as métricas", "erro", err)
		return 1
	}

	awsCfg, err := config.LoadDefaultConfig(ctx, config.WithRegion(cfg.Region))
	if err != nil {
		slog.Error("erro ao carregar configuração AWS", "erro", err)
		return 1
	}

	// O otelaws vai no cliente do DynamoDB inteiro; no SQS, só no DeleteMessage (ADR 0049).
	dynamo := dynamodb.NewFromConfig(awsCfg, func(o *dynamodb.Options) {
		otelaws.AppendMiddlewares(&o.APIOptions)
	})
	store := &DynamoStore{db: dynamo, table: cfg.Table}
	// O transport instrumentado leva o traceparent ao ngo-service, que continua o trace.
	ngoHTTP := &http.Client{Timeout: 3 * time.Second, Transport: otelhttp.NewTransport(http.DefaultTransport)}
	consumer := NewConsumer(
		sqs.NewFromConfig(awsCfg),
		cfg.QueueURL,
		&HTTPNGOClient{baseURL: cfg.NGOURL, http: ngoHTTP},
		store,
		metrics,
	)

	server := &http.Server{
		Addr:              ":" + cfg.Port,
		Handler:           instrument(routes(consumer, store)),
		ReadHeaderTimeout: 5 * time.Second,
	}

	consumerDone := make(chan struct{})
	go func() {
		consumer.Run(ctx)
		close(consumerDone)
	}()

	serverErr := make(chan error, 1)
	go func() {
		slog.Info("analytics-service rodando", "porta", cfg.Port)
		serverErr <- server.ListenAndServe()
	}()

	exitCode := 0
	select {
	case <-ctx.Done():
		slog.Info("sinal de parada recebido")
	case err := <-serverErr:
		slog.Error("servidor HTTP parou", "erro", err)
		exitCode = 1
		stop()
	}

	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := server.Shutdown(shutdownCtx); err != nil && !errors.Is(err, http.ErrServerClosed) {
		slog.Error("erro ao desligar o servidor HTTP", "erro", err)
	}
	<-consumerDone

	// Por último: a telemetria pendente inclui a da mensagem que estava em andamento.
	otelCtx, cancelOTel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancelOTel()
	if err := shutdownOTel(otelCtx); err != nil {
		slog.Error("erro ao enviar a telemetria pendente", "erro", err)
	}
	slog.Info("analytics-service encerrado")
	return exitCode
}

// instrument cria um span por requisição, nomeado pela rota e com o http.route, e deixa o /health de fora.
func instrument(mux http.Handler) http.Handler {
	return otelhttp.NewHandler(otelhttp.RouteMiddleware(mux), "",
		otelhttp.WithRouteTracking(),
		otelhttp.WithFilter(func(r *http.Request) bool {
			return r.URL.Path != "/health"
		}),
	)
}

func loadConfig() (Config, error) {
	causes := os.Getenv("CAUSAS_CONHECIDAS")
	cfg := Config{
		Port:        os.Getenv("PORT"),
		Region:      os.Getenv("AWS_REGION"),
		QueueURL:    os.Getenv("AWS_SQS_URL"),
		Table:       os.Getenv("AWS_DYNAMODB_TABLE"),
		NGOURL:      os.Getenv("NGO_SERVICE_URL"),
		KnownCauses: splitList(causes),
	}
	if cfg.Port == "" {
		cfg.Port = "8084"
	}

	required := map[string]string{
		"AWS_REGION":         cfg.Region,
		"AWS_SQS_URL":        cfg.QueueURL,
		"AWS_DYNAMODB_TABLE": cfg.Table,
		"NGO_SERVICE_URL":    cfg.NGOURL,
		"CAUSAS_CONHECIDAS":  strings.Join(cfg.KnownCauses, ","),
	}
	var missing []string
	for name, value := range required {
		if value == "" {
			missing = append(missing, name)
		}
	}
	if len(missing) > 0 {
		sort.Strings(missing)
		return cfg, fmt.Errorf("variáveis obrigatórias ausentes: %s", strings.Join(missing, ", "))
	}
	return cfg, nil
}

// splitList separa a lista por vírgula, sem espaços nas pontas e sem itens vazios.
func splitList(s string) []string {
	var items []string
	for item := range strings.SplitSeq(s, ",") {
		if item = strings.TrimSpace(item); item != "" {
			items = append(items, item)
		}
	}
	return items
}
