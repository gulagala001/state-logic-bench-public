package main

import (
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"time"

	"github.com/go-chi/chi/v5"
	bolt "go.etcd.io/bbolt"
)

func main() {
	port := flag.Int("port", 8080, "HTTP port")
	dir := flag.String("data-dir", "./data", "directory for rollout state")
	cluster := flag.String("cluster-url", "", "cluster applier URL")
	flag.Parse()
	if *cluster == "" {
		log.Fatal("--cluster-url is required")
	}
	if err := os.MkdirAll(*dir, 0700); err != nil {
		log.Fatal(err)
	}
	db, err := bolt.Open(filepath.Join(*dir, "rollouts.db"), 0600, &bolt.Options{Timeout: time.Second})
	if err != nil {
		log.Fatal(err)
	}
	defer db.Close()
	if err := db.Update(func(tx *bolt.Tx) error {
		_, err := tx.CreateBucketIfNotExists(rollouts)
		return err
	}); err != nil {
		log.Fatal(err)
	}
	api := &orchestrator{db: db, cluster: *cluster, client: &http.Client{Timeout: 2 * time.Second}}
	r := chi.NewRouter()
	r.Get("/health", func(w http.ResponseWriter, r *http.Request) { reply(w, 200, map[string]bool{"ready": true}) })
	r.Post("/rollouts", api.create)
	r.Get("/rollouts/{id}", api.get)
	r.Post("/rollouts/{id}/health", api.health)
	r.Post("/rollouts/{id}/promote", api.promote)
	r.Post("/rollouts/{id}/abort", api.abort)
	server := &http.Server{Addr: fmt.Sprintf("127.0.0.1:%d", *port), Handler: r, ReadHeaderTimeout: 5 * time.Second}
	log.Print(server.ListenAndServe())
}
