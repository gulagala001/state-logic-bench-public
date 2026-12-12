package main

import (
	"encoding/json"
	"flag"
	"log"
	"net/http"
	"regexp"
	"strconv"
	"time"
)

type Record struct {
	Token string `json:"token"`
	Line  string `json:"line"`
}

func main() {
	port := flag.String("port", "8080", "HTTP port")
	input := flag.String("input-dir", ".", "application logs")
	data := flag.String("data-dir", ".", "relay state")
	flag.Parse()
	relay := NewRelay(*input, *data)
	valid := regexp.MustCompile("^[A-Za-z0-9-]+$")
	http.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	http.HandleFunc("GET /streams/{source}/next", func(w http.ResponseWriter, r *http.Request) {
		source := r.PathValue("source")
		ms, err := strconv.Atoi(r.URL.Query().Get("wait_ms"))
		if err != nil || ms < 0 || !valid.MatchString(source) {
			http.Error(w, "bad request", http.StatusBadRequest)
			return
		}
		rec, err := relay.Next(r.Context(), source, time.Duration(ms)*time.Millisecond)
		switch {
		case err != nil:
			http.Error(w, err.Error(), http.StatusInternalServerError)
		case rec == nil:
			w.WriteHeader(http.StatusNoContent)
		default:
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(rec)
		}
	})
	http.HandleFunc("POST /streams/{source}/ack", func(w http.ResponseWriter, r *http.Request) {
		source := r.PathValue("source")
		var rec Record
		if !valid.MatchString(source) || json.NewDecoder(r.Body).Decode(&rec) != nil || rec.Token == "" {
			http.Error(w, "bad request", http.StatusBadRequest)
			return
		}
		accepted, err := relay.Ack(source, rec.Token)
		switch {
		case err != nil:
			http.Error(w, err.Error(), http.StatusInternalServerError)
		case !accepted:
			http.Error(w, "not outstanding", http.StatusConflict)
		default:
			w.WriteHeader(http.StatusNoContent)
		}
	})
	log.Fatal(http.ListenAndServe("127.0.0.1:"+*port, nil))
}
