package main

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	dtypes "github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

type fakeDynamo struct {
	in  *dynamodb.TransactWriteItemsInput
	err error
}

func (f *fakeDynamo) TransactWriteItems(_ context.Context, in *dynamodb.TransactWriteItemsInput, _ ...func(*dynamodb.Options)) (*dynamodb.TransactWriteItemsOutput, error) {
	f.in = in
	return &dynamodb.TransactWriteItemsOutput{}, f.err
}

func (f *fakeDynamo) Query(context.Context, *dynamodb.QueryInput, ...func(*dynamodb.Options)) (*dynamodb.QueryOutput, error) {
	return &dynamodb.QueryOutput{}, nil
}

func TestRecordKeys(t *testing.T) {
	db := &fakeDynamo{}
	s := &DynamoStore{db: db, table: "SolidaryTechAnalytics"}
	ev := DonationEvent{ID: 7, NgoID: 1, Amount: "10.56", CreatedAt: time.Date(2026, 11, 28, 13, 44, 28, 123456000, time.UTC)}

	if err := s.Record(context.Background(), ev, "2026-11-28", "Educação"); err != nil {
		t.Fatal(err)
	}

	items := db.in.TransactItems
	if len(items) != 3 {
		t.Fatalf("itens na transação = %d, esperado 3", len(items))
	}
	if pk := attrS(items[0].Put.Item["PK"]); pk != "DOACAO#7#2026-11-28T13:44:28.123456Z" {
		t.Errorf("marcador PK = %s", pk)
	}
	if aws.ToString(items[0].Put.ConditionExpression) != "attribute_not_exists(PK)" {
		t.Error("o marcador precisa da condição de não existir")
	}
	if pk, sk := attrS(items[1].Update.Key["PK"]), attrS(items[1].Update.Key["SK"]); pk != "ONG#1" || sk != "DIA#2026-11-28" {
		t.Errorf("total da ONG = %s · %s", pk, sk)
	}
	if pk, sk := attrS(items[2].Update.Key["PK"]), attrS(items[2].Update.Key["SK"]); pk != "DIA#2026-11-28" || sk != "CAUSA#Educação" {
		t.Errorf("total da causa = %s · %s", pk, sk)
	}
	if v := attrN(items[2].Update.ExpressionAttributeValues[":valor"]); v != "10.56" {
		t.Errorf("valor somado = %s, esperado 10.56", v)
	}
}

func TestRecordDuplicate(t *testing.T) {
	db := &fakeDynamo{err: &dtypes.TransactionCanceledException{
		CancellationReasons: []dtypes.CancellationReason{
			{Code: aws.String("ConditionalCheckFailed")},
			{Code: aws.String("None")},
			{Code: aws.String("None")},
		},
	}}
	s := &DynamoStore{db: db, table: "SolidaryTechAnalytics"}

	err := s.Record(context.Background(), DonationEvent{ID: 7, NgoID: 1, Amount: "10.56"}, "2026-11-28", "Educação")
	if !errors.Is(err, ErrAlreadyRecorded) {
		t.Errorf("erro = %v, esperado ErrAlreadyRecorded", err)
	}
}

func TestMarkerKey(t *testing.T) {
	created := time.Date(2026, 11, 28, 13, 44, 28, 123456000, time.UTC)
	first := markerKey(DonationEvent{ID: 1, CreatedAt: created})

	tests := []struct {
		name string
		ev   DonationEvent
		same bool
	}{
		{"mesmo instante em outro fuso", DonationEvent{ID: 1, CreatedAt: created.In(saoPaulo)}, true},
		{"mesmo número em outro dia", DonationEvent{ID: 1, CreatedAt: created.AddDate(0, 0, 1)}, false},
		{"outro número no mesmo instante", DonationEvent{ID: 2, CreatedAt: created}, false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := markerKey(tt.ev) == first; got != tt.same {
				t.Errorf("mesma chave = %v, esperado %v (%s)", got, tt.same, markerKey(tt.ev))
			}
		})
	}
}

// markerTable recusa o marcador repetido, como a tabela de verdade.
type markerTable struct {
	fakeDynamo
	markers map[string]bool
	sums    int
}

func (m *markerTable) TransactWriteItems(_ context.Context, in *dynamodb.TransactWriteItemsInput, _ ...func(*dynamodb.Options)) (*dynamodb.TransactWriteItemsOutput, error) {
	key := attrS(in.TransactItems[0].Put.Item["PK"])
	if m.markers[key] {
		return nil, &dtypes.TransactionCanceledException{
			CancellationReasons: []dtypes.CancellationReason{{Code: aws.String("ConditionalCheckFailed")}},
		}
	}
	m.markers[key] = true
	m.sums++
	return &dynamodb.TransactWriteItemsOutput{}, nil
}

func TestRepeatedMessageCountsOnce(t *testing.T) {
	table := &markerTable{markers: map[string]bool{}}
	c := NewConsumer(nil, "fila", fakeNGO{cause: "Educação"}, &DynamoStore{db: table}, nil)

	deliveries := []struct {
		name     string
		created  string
		wantSums int
	}{
		{"primeira entrega", "2027-01-02T10:00:00.123456Z", 1},
		{"a mesma mensagem de novo", "2027-01-02T10:00:00.123456Z", 1},
		{"a doação 1 do dia seguinte", "2027-01-03T10:00:00.654321Z", 2},
	}
	for _, d := range deliveries {
		body := `{"id":1,"ngo_id":1,"amount":10.56,"created_at":"` + d.created + `"}`
		if !c.process(context.Background(), message(body)) {
			t.Errorf("%s: a mensagem deveria ser apagada da fila", d.name)
		}
		if table.sums != d.wantSums {
			t.Errorf("%s: somas = %d, esperado %d", d.name, table.sums, d.wantSums)
		}
	}
}
