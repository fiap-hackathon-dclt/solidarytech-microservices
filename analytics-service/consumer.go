package main

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"strings"
	"sync/atomic"
	"time"
	_ "time/tzdata"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/sqs"
	"github.com/aws/aws-sdk-go-v2/service/sqs/types"
	"go.opentelemetry.io/contrib/instrumentation/github.com/aws/aws-sdk-go-v2/otelaws"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	semconv "go.opentelemetry.io/otel/semconv/v1.45.0"
	"go.opentelemetry.io/otel/trace"
)

const (
	unknownCause   = "desconhecida"
	processTimeout = 15 * time.Second
	receiveBackoff = 5 * time.Second
)

var saoPaulo = mustLoadLocation("America/Sao_Paulo")

type DonationEvent struct {
	ID        int         `json:"id"`
	NgoID     int         `json:"ngo_id"`
	Amount    json.Number `json:"amount"`
	CreatedAt time.Time   `json:"created_at"`
}

type QueueAPI interface {
	ReceiveMessage(ctx context.Context, in *sqs.ReceiveMessageInput, optFns ...func(*sqs.Options)) (*sqs.ReceiveMessageOutput, error)
	DeleteMessage(ctx context.Context, in *sqs.DeleteMessageInput, optFns ...func(*sqs.Options)) (*sqs.DeleteMessageOutput, error)
}

type NGOClient interface {
	Cause(ctx context.Context, ngoID int) (string, error)
}

type Recorder interface {
	Record(ctx context.Context, ev DonationEvent, day, cause string) error
}

type Consumer struct {
	queue     QueueAPI
	queueURL  string
	queueName string
	ngos      NGOClient
	recorder  Recorder
	metrics   *Metrics
	heartbeat atomic.Int64
}

func NewConsumer(queue QueueAPI, queueURL string, ngos NGOClient, recorder Recorder, metrics *Metrics) *Consumer {
	c := &Consumer{
		queue:     queue,
		queueURL:  queueURL,
		queueName: queueURL[strings.LastIndex(queueURL, "/")+1:],
		ngos:      ngos,
		recorder:  recorder,
		metrics:   metrics,
	}
	c.beat()
	return c
}

func (c *Consumer) beat() {
	c.heartbeat.Store(time.Now().Unix())
}

func (c *Consumer) Stalled(limit time.Duration) bool {
	return time.Since(time.Unix(c.heartbeat.Load(), 0)) > limit
}

// Run lê a fila sem span: cada espera de 20 s viraria um trace vazio (ADR 0049).
func (c *Consumer) Run(ctx context.Context) {
	slog.Info("consumindo a fila", "fila", c.queueURL)
	for ctx.Err() == nil {
		out, err := c.queue.ReceiveMessage(ctx, &sqs.ReceiveMessageInput{
			QueueUrl:              aws.String(c.queueURL),
			MaxNumberOfMessages:   10,
			WaitTimeSeconds:       20,
			MessageAttributeNames: []string{"All"},
		})
		c.beat()
		if err != nil {
			if ctx.Err() == nil {
				slog.Error("erro ao ler a fila", "erro", err)
				sleep(ctx, receiveBackoff)
			}
			continue
		}
		for _, m := range out.Messages {
			if ctx.Err() != nil {
				break
			}
			c.handle(ctx, m)
		}
	}
	slog.Info("consumo da fila encerrado")
}

// Processa com prazo próprio: um SIGTERM no meio não interrompe a mensagem em andamento.
func (c *Consumer) handle(ctx context.Context, m types.Message) {
	work, cancel := context.WithTimeout(context.WithoutCancel(ctx), processTimeout)
	defer cancel()

	work, span := c.startProcessSpan(work, m)
	defer span.End()

	if !c.process(work, m) {
		span.SetStatus(codes.Error, "mensagem não processada; volta para a fila")
		return
	}
	if _, err := c.queue.DeleteMessage(work, &sqs.DeleteMessageInput{
		QueueUrl:      aws.String(c.queueURL),
		ReceiptHandle: m.ReceiptHandle,
	}, withSpan); err != nil {
		slog.ErrorContext(work, "erro ao apagar a mensagem", "mensagem", aws.ToString(m.MessageId), "erro", err)
	}
}

// startProcessSpan abre o span da mensagem como filho da doação, com link para ela (ADR 0015).
func (c *Consumer) startProcessSpan(ctx context.Context, m types.Message) (context.Context, trace.Span) {
	carrier := propagation.MapCarrier{}
	for key, attr := range m.MessageAttributes {
		carrier[key] = aws.ToString(attr.StringValue)
	}
	parent := otel.GetTextMapPropagator().Extract(ctx, carrier)

	opts := []trace.SpanStartOption{
		trace.WithSpanKind(trace.SpanKindConsumer),
		trace.WithAttributes(
			semconv.MessagingSystemNameAWSSQS,
			semconv.MessagingOperationTypeProcess,
			semconv.MessagingOperationName("process"),
			semconv.MessagingDestinationName(c.queueName),
			semconv.MessagingMessageID(aws.ToString(m.MessageId)),
		),
	}
	if producer := trace.SpanContextFromContext(parent); producer.IsValid() {
		opts = append(opts, trace.WithLinks(trace.Link{SpanContext: producer}))
	}
	return otel.Tracer(serviceName).Start(parent, "process "+c.queueName, opts...)
}

// withSpan liga o otelaws só nesta chamada, e não no cliente SQS inteiro (ADR 0049).
func withSpan(o *sqs.Options) {
	otelaws.AppendMiddlewares(&o.APIOptions)
}

// Devolve true quando a mensagem pode ser apagada da fila.
func (c *Consumer) process(ctx context.Context, m types.Message) bool {
	var ev DonationEvent
	if err := json.Unmarshal([]byte(aws.ToString(m.Body)), &ev); err != nil || !ev.valid() {
		slog.ErrorContext(ctx, "evento ilegível", "mensagem", aws.ToString(m.MessageId), "erro", err)
		return false
	}

	cause, err := c.ngos.Cause(ctx, ev.NgoID)
	ngoMissing := errors.Is(err, ErrNGONotFound)
	switch {
	case ngoMissing:
		slog.WarnContext(ctx, "doação para ONG inexistente", "doacao", ev.ID, "ngo_id", ev.NgoID)
		cause = unknownCause
	case err != nil:
		slog.ErrorContext(ctx, "erro ao consultar a ONG", "doacao", ev.ID, "ngo_id", ev.NgoID, "erro", err)
		return false
	case cause == "":
		cause = unknownCause
	}

	err = c.recorder.Record(ctx, ev, DayInSaoPaulo(ev.CreatedAt), cause)
	switch {
	case errors.Is(err, ErrAlreadyRecorded):
		slog.InfoContext(ctx, "doação já somada", "doacao", ev.ID)
	case err != nil:
		slog.ErrorContext(ctx, "erro ao gravar os totais", "doacao", ev.ID, "erro", err)
		return false
	default:
		// Só conta depois de gravar: duplicata e falha que volta para a fila não contam duas vezes.
		amount, _ := ev.Amount.Float64()
		c.metrics.Recorded(ctx, amount, cause, ngoMissing)
		slog.InfoContext(ctx, "doação somada", "doacao", ev.ID, "causa", cause, "valor", ev.Amount.String())
	}
	return true
}

func (ev DonationEvent) valid() bool {
	_, err := ev.Amount.Float64()
	return ev.ID > 0 && err == nil && !ev.CreatedAt.IsZero()
}

func DayInSaoPaulo(t time.Time) string {
	return t.In(saoPaulo).Format(time.DateOnly)
}

func mustLoadLocation(name string) *time.Location {
	loc, err := time.LoadLocation(name)
	if err != nil {
		panic(err)
	}
	return loc
}

func sleep(ctx context.Context, d time.Duration) {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
	case <-t.C:
	}
}
