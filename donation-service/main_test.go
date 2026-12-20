package main

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"go.opentelemetry.io/otel"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
)

const (
	insertQuery = "INSERT INTO donations (ngo_id, amount, donor_name, status) VALUES ($1, $2, $3, $4) RETURNING id, amount, created_at"
	selectQuery = "SELECT id, ngo_id, amount, donor_name, status, created_at FROM donations ORDER BY id DESC"
)

var (
	createdAt   = time.Date(2026, 11, 30, 12, 0, 0, 0, time.UTC)
	columns     = []string{"id", "ngo_id", "amount", "donor_name", "status", "created_at"}
	errBancoOff = errors.New("conexão com o banco perdida")
)

func newApp(t *testing.T) (*App, sqlmock.Sqlmock) {
	t.Helper()
	db, mock, err := sqlmock.New(sqlmock.QueryMatcherOption(sqlmock.QueryMatcherEqual))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := mock.ExpectationsWereMet(); err != nil {
			t.Errorf("o banco não recebeu o que o teste esperava: %v", err)
		}
		_ = db.Close()
	})
	return &App{DB: db}, mock
}

func call(h http.HandlerFunc, method, body string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	h(rec, httptest.NewRequest(method, "/donations", strings.NewReader(body)))
	return rec
}

func TestHealth(t *testing.T) {
	app, _ := newApp(t)
	rec := call(app.HealthHandler, http.MethodGet, "")

	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "donation-service") {
		t.Errorf("health = %d %s", rec.Code, rec.Body.String())
	}
}

func TestDonationHealth(t *testing.T) {
	tests := []struct {
		name   string
		expect func(*sqlmock.ExpectedPing)
		want   int
	}{
		{"banco responde", func(*sqlmock.ExpectedPing) {}, http.StatusOK},
		{"banco recusa", func(p *sqlmock.ExpectedPing) { p.WillReturnError(errBancoOff) }, http.StatusServiceUnavailable},
		{"banco não responde a tempo", func(p *sqlmock.ExpectedPing) { p.WillDelayFor(healthTimeout + time.Second) }, http.StatusServiceUnavailable},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			db, mock, err := sqlmock.New(sqlmock.MonitorPingsOption(true))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = db.Close() })
			tt.expect(mock.ExpectPing())

			rec := call((&App{DB: db}).DonationHealthHandler, http.MethodGet, "")

			if rec.Code != tt.want {
				t.Errorf("status = %d, esperado %d", rec.Code, tt.want)
			}
			if err := mock.ExpectationsWereMet(); err != nil {
				t.Errorf("o banco não foi consultado: %v", err)
			}
		})
	}
}

// A sonda roda a cada 30 s: se entrasse na telemetria, encheria os traces e o SLI de teste.
func TestHealthChecksStayOutOfTelemetry(t *testing.T) {
	spans := tracetest.NewSpanRecorder()
	previous := otel.GetTracerProvider()
	otel.SetTracerProvider(sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(spans)))
	t.Cleanup(func() { otel.SetTracerProvider(previous) })

	ok := func(http.ResponseWriter, *http.Request) {}
	mux := http.NewServeMux()
	for _, path := range []string{"/health", "/donations/health", "/donations"} {
		mux.HandleFunc(path, ok)
	}
	h := instrument(mux)
	for _, path := range []string{"/health", "/donations/health", "/donations"} {
		h.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, path, nil))
	}

	if got := len(spans.Ended()); got != 1 {
		t.Errorf("spans = %d, esperado 1, só o do /donations", got)
	}
}

func TestCreateDonationReturnsStoredAmount(t *testing.T) {
	app, mock := newApp(t)
	mock.ExpectQuery(insertQuery).
		WithArgs(1, 10.555, "Maria", "APPROVED").
		WillReturnRows(sqlmock.NewRows([]string{"id", "amount", "created_at"}).AddRow(7, 10.56, createdAt))

	rec := call(app.DonationHandler, http.MethodPost, `{"ngo_id":1,"amount":10.555,"donor_name":"Maria"}`)

	if rec.Code != http.StatusCreated {
		t.Fatalf("status = %d, esperado 201", rec.Code)
	}
	var got Donation
	if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if got.ID != 7 || got.Amount != 10.56 || got.Status != "APPROVED" {
		t.Errorf("resposta = %+v, esperado id 7, valor gravado 10.56 e status APPROVED", got)
	}
}

func TestCreateDonationRejectsInvalidPayload(t *testing.T) {
	app, _ := newApp(t)
	rec := call(app.DonationHandler, http.MethodPost, `{"ngo_id":`)

	if rec.Code != http.StatusBadRequest {
		t.Errorf("status = %d, esperado 400", rec.Code)
	}
}

func TestCreateDonationDatabaseError(t *testing.T) {
	app, mock := newApp(t)
	mock.ExpectQuery(insertQuery).
		WithArgs(1, 10.0, "Maria", "APPROVED").
		WillReturnError(errBancoOff)

	rec := call(app.DonationHandler, http.MethodPost, `{"ngo_id":1,"amount":10,"donor_name":"Maria"}`)

	if rec.Code != http.StatusInternalServerError {
		t.Errorf("status = %d, esperado 500", rec.Code)
	}
}

func TestListDonations(t *testing.T) {
	app, mock := newApp(t)
	mock.ExpectQuery(selectQuery).WillReturnRows(sqlmock.NewRows(columns).
		AddRow(2, 1, 50.25, "Bruno", "APPROVED", createdAt).
		AddRow(1, 2, 10.56, "Ana", "APPROVED", createdAt))

	rec := call(app.DonationHandler, http.MethodGet, "")

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, esperado 200", rec.Code)
	}
	var got []Donation
	if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if len(got) != 2 || got[0].ID != 2 || got[1].DonorName != "Ana" {
		t.Errorf("lista = %+v", got)
	}
}

func TestListDonationsErrors(t *testing.T) {
	tests := []struct {
		name   string
		expect func(sqlmock.Sqlmock)
	}{
		{"consulta falha", func(m sqlmock.Sqlmock) {
			m.ExpectQuery(selectQuery).WillReturnError(errBancoOff)
		}},
		{"linha ilegível não vira doação zerada", func(m sqlmock.Sqlmock) {
			m.ExpectQuery(selectQuery).WillReturnRows(sqlmock.NewRows(columns).
				AddRow(1, 1, 10.0, "Ana", "APPROVED", "não é uma data"))
		}},
		{"conexão cai no meio da leitura", func(m sqlmock.Sqlmock) {
			m.ExpectQuery(selectQuery).WillReturnRows(sqlmock.NewRows(columns).
				AddRow(2, 1, 50.25, "Bruno", "APPROVED", createdAt).
				AddRow(1, 2, 10.56, "Ana", "APPROVED", createdAt).
				RowError(1, errBancoOff))
		}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			app, mock := newApp(t)
			tt.expect(mock)

			rec := call(app.DonationHandler, http.MethodGet, "")

			if rec.Code != http.StatusInternalServerError {
				t.Errorf("status = %d, esperado 500", rec.Code)
			}
		})
	}
}

func TestMethodNotAllowed(t *testing.T) {
	app, _ := newApp(t)
	rec := call(app.DonationHandler, http.MethodPut, "")

	if rec.Code != http.StatusMethodNotAllowed {
		t.Errorf("status = %d, esperado 405", rec.Code)
	}
}
