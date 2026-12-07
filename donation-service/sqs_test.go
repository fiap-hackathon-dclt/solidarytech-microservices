package main

import (
	"context"
	"testing"

	"github.com/aws/aws-sdk-go-v2/aws"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
)

func TestTraceAttributesCarryTraceparent(t *testing.T) {
	previous := otel.GetTextMapPropagator()
	otel.SetTextMapPropagator(propagation.TraceContext{})
	t.Cleanup(func() { otel.SetTextMapPropagator(previous) })

	sc := trace.NewSpanContext(trace.SpanContextConfig{
		TraceID:    trace.TraceID{0x0a},
		SpanID:     trace.SpanID{0x0b},
		TraceFlags: trace.FlagsSampled,
	})
	attrs := traceAttributes(trace.ContextWithSpanContext(context.Background(), sc))

	got := aws.ToString(attrs["traceparent"].StringValue)
	want := "00-0a000000000000000000000000000000-0b00000000000000-01"
	if got != want || aws.ToString(attrs["traceparent"].DataType) != "String" {
		t.Errorf("traceparent = %q (%s), esperado %q (String)", got, aws.ToString(attrs["traceparent"].DataType), want)
	}
}

func TestTraceAttributesWithoutSpan(t *testing.T) {
	if attrs := traceAttributes(context.Background()); len(attrs) != 0 {
		t.Errorf("sem span, a mensagem não deveria levar atributos: %v", attrs)
	}
}
