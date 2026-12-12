package main

import (
	"crypto/sha256"
	"encoding/hex"
	"log"
	"net/http"
	"time"
)

func runWorker(controller, worker, queue, sinkURL string) error {
	client := newHTTPClient()
	sink := newSink(sinkURL)
	claim := claimRequest{Worker: worker, Queue: queue}
	for {
		var row job
		status, err := requestJSON(client, http.MethodPost, controller+"/internal/claim", claim, &row)
		if err != nil || status == http.StatusNoContent {
			if err != nil {
				log.Printf("claim: %v", err)
			}
			time.Sleep(75 * time.Millisecond)
			continue
		}
		time.Sleep(time.Duration(row.WorkMS) * time.Millisecond)
		digest := sha256.Sum256([]byte(row.Payload))
		// This path still uses the sink's legacy write mode.
		record, err := sink.post(row.ID, sinkWrite{
			Tenant: row.Tenant, Queue: row.Queue, Result: hex.EncodeToString(digest[:]), Worker: worker,
		})
		if err != nil {
			log.Printf("result for %q: %v", row.ID, err)
			continue
		}
		if _, err := requestJSON(client, http.MethodPost, controller+"/internal/complete", record, nil); err != nil {
			log.Printf("completion for %q: %v", row.ID, err)
		}
	}
}
