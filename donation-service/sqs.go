package main

import (
	"context"
	"encoding/json"
	"log/slog"
	"strings"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/sqs"
	"github.com/aws/aws-sdk-go-v2/service/sqs/types"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	semconv "go.opentelemetry.io/otel/semconv/v1.45.0"
	"go.opentelemetry.io/otel/trace"
)

// sendNotificationEvent publica a doação num span PRODUCER, e o contexto dele vai na mensagem (ADR 0048).
func (a *App) sendNotificationEvent(ctx context.Context, d Donation) {
	queue := a.SqsQueueURL[strings.LastIndex(a.SqsQueueURL, "/")+1:]
	ctx, span := otel.Tracer(serviceName).Start(ctx, "send "+queue,
		trace.WithSpanKind(trace.SpanKindProducer),
		trace.WithAttributes(
			semconv.MessagingSystemNameAWSSQS,
			semconv.MessagingOperationTypeSend,
			semconv.MessagingOperationName("send"),
			semconv.MessagingDestinationName(queue),
		),
	)
	defer span.End()

	body, _ := json.Marshal(d)
	_, err := a.SqsClient.SendMessage(ctx, &sqs.SendMessageInput{
		MessageBody:       aws.String(string(body)),
		QueueUrl:          aws.String(a.SqsQueueURL),
		MessageAttributes: traceAttributes(ctx),
	})
	if err != nil {
		span.SetStatus(codes.Error, err.Error())
		slog.ErrorContext(ctx, "Falha ao despachar evento SQS", "erro", err)
	}
}

// traceAttributes põe o traceparent nos atributos da mensagem; o otelaws só o põe no cabeçalho HTTP.
func traceAttributes(ctx context.Context) map[string]types.MessageAttributeValue {
	carrier := propagation.MapCarrier{}
	otel.GetTextMapPropagator().Inject(ctx, carrier)

	attrs := make(map[string]types.MessageAttributeValue, len(carrier))
	for key, value := range carrier {
		attrs[key] = types.MessageAttributeValue{
			DataType:    aws.String("String"),
			StringValue: aws.String(value),
		}
	}
	return attrs
}
