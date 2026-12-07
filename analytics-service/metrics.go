package main

import (
	"context"
	"errors"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
)

const otherCauses = "outras"

// Metrics guarda os contadores de negócio (ADRs 0010, 0014 e 0049). Com nil, não conta nada.
type Metrics struct {
	amount     metric.Float64Counter
	missingNGO metric.Int64Counter
	known      map[string]bool
}

func NewMetrics(meter metric.Meter, knownCauses []string) (*Metrics, error) {
	amount, err1 := meter.Float64Counter("solidarytech.doacoes.valor",
		metric.WithUnit("{BRL}"),
		metric.WithDescription("Valor arrecadado, por causa"))
	missingNGO, err2 := meter.Int64Counter("solidarytech.doacoes.ong_inexistente",
		metric.WithUnit("{doacao}"),
		metric.WithDescription("Doações para ONG que não existe no ngo-service"))
	if err := errors.Join(err1, err2); err != nil {
		return nil, err
	}

	known := make(map[string]bool, len(knownCauses))
	for _, c := range knownCauses {
		known[c] = true
	}
	return &Metrics{amount: amount, missingNGO: missingNGO, known: known}, nil
}

// Recorded conta uma doação já gravada; a causa fora da lista vira "outras" para limitar as séries (ADR 0013).
func (m *Metrics) Recorded(ctx context.Context, amount float64, cause string, ngoMissing bool) {
	if m == nil {
		return
	}
	label := otherCauses
	if m.known[cause] {
		label = cause
	}
	m.amount.Add(ctx, amount, metric.WithAttributes(attribute.String("causa", label)))
	if ngoMissing {
		m.missingNGO.Add(ctx, 1)
	}
}
