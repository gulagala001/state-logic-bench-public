package quic

import (
	"io"
	"testing"

	"github.com/quic-go/quic-go/internal/monotime"
	"github.com/quic-go/quic-go/internal/protocol"
	"github.com/quic-go/quic-go/internal/wire"
	"github.com/stretchr/testify/require"
)

func TestSLBA1ReproMaxStreamsCoalesce(t *testing.T) {
	c := newServerTestConnection(t, nil, &Config{MaxIncomingUniStreams: 2}, false).conn.Conn
	require.NoError(t, c.handleTransportParameters(&wire.TransportParameters{InitialSourceConnectionID: protocol.ZeroLengthConnectionID}))
	// Let two incoming uni streams reach EOF before giving the server a send opportunity.
	for _, id := range []protocol.StreamID{2, 6} {
		require.NoError(t, c.streamsMap.HandleStreamFrame(&wire.StreamFrame{StreamID: id, Fin: true}, monotime.Now()))
		s, err := c.AcceptUniStream(t.Context())
		require.NoError(t, err)
		_, err = io.ReadAll(s)
		require.NoError(t, err)
	}
	p := packetPacker{framer: c.framer, retransmissionQueue: c.retransmissionQueue}
	pl := p.composeNextPacket(1200, false, false, monotime.Now(), protocol.Version1)
	var limits []protocol.StreamNum
	for _, f := range pl.frames {
		if ms, ok := f.Frame.(*wire.MaxStreamsFrame); ok && ms.Type == protocol.StreamTypeUni {
			limits = append(limits, ms.MaxStreamNum)
		}
	}
	require.Equal(t, []protocol.StreamNum{4}, limits)
}
