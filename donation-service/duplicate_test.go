package main

import (
	"errors"
	"net/http"
	"testing"

	"github.com/DATA-DOG/go-sqlmock"
)

func TestDuplicateGuard(t *testing.T) {
	tests := []struct {
		name   string
		guard  *duplicateGuard
		second Donation
		want   error
	}{
		{"ligada, recusa o clique duplo", newDuplicateGuard(), Donation{NgoID: 1, Amount: 50, DonorName: "Maria"}, errDuplicate},
		{"ligada, aceita outro doador", newDuplicateGuard(), Donation{NgoID: 1, Amount: 50, DonorName: "João"}, nil},
		{"ligada, aceita outra ONG", newDuplicateGuard(), Donation{NgoID: 2, Amount: 50, DonorName: "Maria"}, nil},
		{"ligada, aceita outro valor", newDuplicateGuard(), Donation{NgoID: 1, Amount: 80, DonorName: "Maria"}, nil},
		{"desligada, aceita as duas", nil, Donation{NgoID: 1, Amount: 50, DonorName: "Maria"}, nil},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			app, mock := newApp(t)
			app.Duplicates = tt.guard
			inserts := 2
			if tt.want != nil {
				inserts = 1
			}
			for id := range inserts {
				mock.ExpectQuery(insertQuery).WillReturnRows(
					sqlmock.NewRows([]string{"id", "amount", "created_at"}).AddRow(id+1, 50.0, createdAt))
			}

			first := call(app.DonationHandler, http.MethodPost, `{"ngo_id":1,"amount":50,"donor_name":"Maria"}`)
			if first.Code != http.StatusCreated {
				t.Fatalf("primeira doação = %d, esperado 201", first.Code)
			}

			if err := app.save(t.Context(), &tt.second); !errors.Is(err, tt.want) {
				t.Errorf("segunda doação: erro = %v, esperado %v", err, tt.want)
			}
		})
	}
}

func TestGuardFromEnv(t *testing.T) {
	for value, on := range map[string]bool{"": false, "false": false, "1": false, "true": true} {
		t.Run("BLOCK_DUPLICATES="+value, func(t *testing.T) {
			t.Setenv("BLOCK_DUPLICATES", value)

			if got := guardFromEnv() != nil; got != on {
				t.Errorf("ligada = %t, esperado %t", got, on)
			}
		})
	}
}
