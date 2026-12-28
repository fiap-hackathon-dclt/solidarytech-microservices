package main

import (
	"errors"
	"fmt"
	"log/slog"
	"os"
	"sync"
)

var errDuplicate = errors.New("doação repetida")

// duplicateGuard recusa a doação que já chegou, como num clique duplo.
type duplicateGuard struct {
	mu   sync.Mutex
	seen map[string]bool
}

func newDuplicateGuard() *duplicateGuard {
	return &duplicateGuard{seen: map[string]bool{}}
}

// guardFromEnv devolve nil com a trava desligada, que é o padrão.
func guardFromEnv() *duplicateGuard {
	if os.Getenv("BLOCK_DUPLICATES") != "true" {
		return nil
	}
	slog.Info("Trava de doação repetida ligada.")
	return newDuplicateGuard()
}

func (g *duplicateGuard) check(d Donation) error {
	key := fmt.Sprintf("%d|%s|%.0f", d.NgoID, d.DonorName, d.Amount)

	g.mu.Lock()
	defer g.mu.Unlock()
	if g.seen[key] {
		return errDuplicate
	}
	g.seen[key] = true
	return nil
}
