package jetstream_test

import (
	"bufio"
	"errors"
	"io"
	"net"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

type slbA1Pipe struct{ net.Conn }

func (p slbA1Pipe) InProcessConn() (net.Conn, error) { return p.Conn, nil }

func TestSLBA1ReproAsyncPubRepublishDeadlock(t *testing.T) {
	client, peer := net.Pipe()
	defer client.Close()
	go func() {
		defer peer.Close()
		// Complete the connection handshake, then consume publishes without acknowledging them.
		if _, err := io.WriteString(peer, "INFO {\"max_payload\":1024}\r\n"); err != nil {
			return
		}
		r := bufio.NewScanner(peer)
		for r.Scan() {
			if r.Text() == "PING" {
				if _, err := io.WriteString(peer, "PONG\r\n"); err == nil {
					io.Copy(io.Discard, peer)
				}
				return
			}
		}
	}()
	nc, err := nats.Connect(nats.DefaultURL, nats.InProcessServer(slbA1Pipe{client}), nats.NoReconnect(), nats.Timeout(2*time.Second))
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()

	var retried atomic.Bool
	firstErr := make(chan error, 1)
	retryErr := make(chan error, 1)
	handler := func(js jetstream.JetStream, msg *nats.Msg, err error) {
		if retried.Swap(true) {
			return // The retry is not acknowledged either; do not retry it again.
		}
		firstErr <- err
		_, err = js.PublishMsgAsync(msg)
		retryErr <- err
	}
	js, err := jetstream.New(nc, jetstream.WithPublishAsyncTimeout(50*time.Millisecond), jetstream.WithPublishAsyncErrHandler(handler))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := js.PublishAsync("orders", []byte("order")); err != nil {
		t.Fatalf("initial publish: %v", err)
	}
	select {
	case err := <-firstErr:
		if !errors.Is(err, jetstream.ErrAsyncPublishTimeout) {
			t.Fatalf("expected a publish timeout, got %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("unacknowledged publish did not invoke the error handler")
	}
	select {
	case err := <-retryErr:
		if err != nil {
			t.Fatalf("retry from the timeout handler: %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("PublishMsgAsync did not return in the timeout handler")
	}
}
