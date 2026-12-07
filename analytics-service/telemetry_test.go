package main

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/sqs"
	"github.com/aws/aws-sdk-go-v2/service/sqs/types"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/metric/metricdata"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
)

const queueURL = "https://sqs.us-east-1.amazonaws.com/000000000000/solidarytech-donations"

type fakeQueue struct{ deletes int }

func (f *fakeQueue) ReceiveMessage(context.Context, *sqs.ReceiveMessageInput, ...func(*sqs.Options)) (*sqs.ReceiveMessageOutput, error) {
	return &sqs.ReceiveMessageOutput{}, nil
}

func (f *fakeQueue) DeleteMessage(context.Context, *sqs.DeleteMessageInput, ...func(*sqs.Options)) (*sqs.DeleteMessageOutput, error) {
	f.deletes++
	return &sqs.DeleteMessageOutput{}, nil
}

// recordSpans troca o provider global por um que guarda os spans terminados.
func recordSpans(t *testing.T) *tracetest.SpanRecorder {
	t.Helper()
	rec := tracetest.NewSpanRecorder()
	prevTP, prevProp := otel.GetTracerProvider(), otel.GetTextMapPropagator()
	otel.SetTracerProvider(sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(rec)))
	otel.SetTextMapPropagator(propagation.TraceContext{})
	t.Cleanup(func() {
		otel.SetTracerProvider(prevTP)
		otel.SetTextMapPropagator(prevProp)
	})
	return rec
}

func withTraceparent(m types.Message, tp string) types.Message {
	m.MessageAttributes = map[string]types.MessageAttributeValue{
		"traceparent": {DataType: aws.String("String"), StringValue: aws.String(tp)},
	}
	return m
}

func TestHandleContinuesTheDonationTrace(t *testing.T) {
	rec := recordSpans(t)
	queue := &fakeQueue{}
	c := NewConsumer(queue, queueURL, fakeNGO{cause: "Educação"}, &fakeRecorder{}, nil)

	c.handle(context.Background(), withTraceparent(message(validEvent), "00-0a000000000000000000000000000000-0b00000000000000-01"))

	spans := rec.Ended()
	if len(spans) != 1 {
		t.Fatalf("spans = %d, esperado 1", len(spans))
	}
	s := spans[0]
	producer := trace.SpanID{0x0b}
	if s.Name() != "process solidarytech-donations" || s.SpanKind() != trace.SpanKindConsumer {
		t.Errorf("span = %q (%v), esperado process solidarytech-donations (consumer)", s.Name(), s.SpanKind())
	}
	if s.SpanContext().TraceID() != (trace.TraceID{0x0a}) || s.Parent().SpanID() != producer {
		t.Errorf("trace %s, pai %s: esperado o trace da doação e o span de envio como pai", s.SpanContext().TraceID(), s.Parent().SpanID())
	}
	if len(s.Links()) != 1 || s.Links()[0].SpanContext.SpanID() != producer {
		t.Errorf("links = %v, esperado um link para o span de envio", s.Links())
	}
	if queue.deletes != 1 {
		t.Errorf("mensagens apagadas = %d, esperado 1", queue.deletes)
	}
}

func TestHandleWithoutTraceparentStartsANewTrace(t *testing.T) {
	rec := recordSpans(t)
	c := NewConsumer(&fakeQueue{}, queueURL, fakeNGO{cause: "Educação"}, &fakeRecorder{}, nil)

	c.handle(context.Background(), message(validEvent))

	s := rec.Ended()[0]
	if s.Parent().IsValid() || len(s.Links()) != 0 {
		t.Errorf("sem traceparent, o span deveria ser raiz e sem link: pai %v, links %v", s.Parent(), s.Links())
	}
}

func TestHandleMarksErrorAndKeepsTheMessage(t *testing.T) {
	rec := recordSpans(t)
	queue := &fakeQueue{}
	c := NewConsumer(queue, queueURL, fakeNGO{err: errors.New("timeout")}, &fakeRecorder{}, nil)

	c.handle(context.Background(), message(validEvent))

	if s := rec.Ended()[0]; s.Status().Code != codes.Error {
		t.Errorf("status = %v, esperado Error", s.Status().Code)
	}
	if queue.deletes != 0 {
		t.Errorf("mensagens apagadas = %d, esperado 0", queue.deletes)
	}
}

func TestMetricsCountOnlyRecordedDonations(t *testing.T) {
	reader := sdkmetric.NewManualReader()
	m, err := NewMetrics(sdkmetric.NewMeterProvider(sdkmetric.WithReader(reader)).Meter("teste"), []string{"Educação", unknownCause})
	if err != nil {
		t.Fatal(err)
	}

	steps := []struct {
		ngo       fakeNGO
		recordErr error
	}{
		{fakeNGO{cause: "Educação"}, nil},                  // conta 10.56 em Educação
		{fakeNGO{cause: "Esportes"}, nil},                  // fora da lista: conta em outras
		{fakeNGO{err: ErrNGONotFound}, nil},                // conta em desconhecida e em ong_inexistente
		{fakeNGO{cause: "Educação"}, ErrAlreadyRecorded},   // duplicata: não conta
		{fakeNGO{cause: "Educação"}, errors.New("falhou")}, // volta para a fila: não conta
	}
	for _, s := range steps {
		NewConsumer(nil, "fila", s.ngo, &fakeRecorder{err: s.recordErr}, m).process(context.Background(), message(validEvent))
	}

	var rm metricdata.ResourceMetrics
	if err := reader.Collect(context.Background(), &rm); err != nil {
		t.Fatal(err)
	}
	got := map[string]float64{}
	for _, sm := range rm.ScopeMetrics {
		for _, md := range sm.Metrics {
			switch data := md.Data.(type) {
			case metricdata.Sum[float64]:
				for _, dp := range data.DataPoints {
					cause, _ := dp.Attributes.Value(attribute.Key("causa"))
					got[md.Name+"|"+cause.AsString()] = dp.Value
				}
			case metricdata.Sum[int64]:
				for _, dp := range data.DataPoints {
					got[md.Name] = float64(dp.Value)
				}
			}
		}
	}
	want := map[string]float64{
		"solidarytech.doacoes.valor|Educação":     10.56,
		"solidarytech.doacoes.valor|outras":       10.56,
		"solidarytech.doacoes.valor|desconhecida": 10.56,
		"solidarytech.doacoes.ong_inexistente":    1,
	}
	if len(got) != len(want) {
		t.Errorf("séries = %v, esperado %v", got, want)
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s = %v, esperado %v", k, got[k], v)
		}
	}
}

func TestLoadConfigRequiresKnownCauses(t *testing.T) {
	for name, value := range map[string]string{
		"AWS_REGION": "us-east-1", "AWS_SQS_URL": queueURL, "AWS_DYNAMODB_TABLE": "t", "NGO_SERVICE_URL": "http://ngo",
	} {
		t.Setenv(name, value)
	}

	t.Setenv("CAUSAS_CONHECIDAS", " , ")
	if _, err := loadConfig(); err == nil || !strings.Contains(err.Error(), "CAUSAS_CONHECIDAS") {
		t.Errorf("lista vazia deveria impedir a subida: erro %v", err)
	}

	t.Setenv("CAUSAS_CONHECIDAS", "Proteção Animal, Educação ,Fome,desconhecida")
	cfg, err := loadConfig()
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(cfg.KnownCauses, "|") != "Proteção Animal|Educação|Fome|desconhecida" {
		t.Errorf("causas = %q", cfg.KnownCauses)
	}
}
