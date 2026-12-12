package main

import (
	"encoding/json"
	"net/http"

	bolt "go.etcd.io/bbolt"
)

var rollouts = []byte("rollouts")

type request struct {
	ID      string `json:"rollout_id"`
	Service string `json:"service"`
	Target  string `json:"target_version"`
	Stages  []int  `json:"stages"`
}

func (r request) valid() bool {
	if r.ID == "" || r.Service == "" || r.Target == "" {
		return false
	}
	previous := 0
	for _, stage := range r.Stages {
		if stage <= previous || stage > 100 {
			return false
		}
		previous = stage
	}
	return previous == 100
}

type rollout struct {
	request
	Percent  int    `json:"percent"`
	Status   string `json:"status"`
	Healthy  bool   `json:"healthy"`
	Baseline string `json:"baseline"`
	Revision int64  `json:"revision"`
}

type orchestrator struct {
	db      *bolt.DB
	cluster string
	client  *http.Client
}

func (o *orchestrator) load(id string) (*rollout, error) {
	var r *rollout
	err := o.db.View(func(tx *bolt.Tx) error {
		data := tx.Bucket(rollouts).Get([]byte(id))
		if data == nil {
			return nil
		}
		return json.Unmarshal(data, &r)
	})
	return r, err
}

func (o *orchestrator) save(r *rollout) error {
	data, err := json.Marshal(r)
	if err != nil {
		return err
	}
	return o.db.Update(func(tx *bolt.Tx) error {
		return tx.Bucket(rollouts).Put([]byte(r.ID), data)
	})
}
