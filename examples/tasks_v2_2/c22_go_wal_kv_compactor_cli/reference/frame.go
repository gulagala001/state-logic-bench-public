package main

import (
	"bytes"
	"encoding/binary"
	"fmt"
	"hash/crc32"
	"io"
	"math"
	"os"
	"unicode/utf8"
)

const (
	opPut              byte = 1
	opDelete           byte = 2
	frameMagic              = "WKV1"
	headerBytes             = 12 // magic, payload length, CRC32 of magic and length
	payloadPrefixBytes      = 5  // opcode, key length
	trailerBytes            = 4  // CRC32 of the payload
)

type record struct {
	op         byte
	key, value string
}

func encodeRecord(r record) ([]byte, error) {
	length := uint64(payloadPrefixBytes) + uint64(len(r.key)) + uint64(len(r.value))
	if length > math.MaxUint32 || length+headerBytes+trailerBytes > math.MaxInt {
		return nil, fmt.Errorf("record too large")
	}
	b := make([]byte, headerBytes+int(length)+trailerBytes)
	copy(b, frameMagic)
	binary.LittleEndian.PutUint32(b[4:8], uint32(length))
	binary.LittleEndian.PutUint32(b[8:12], crc32.ChecksumIEEE(b[:8]))
	payload := b[headerBytes : len(b)-trailerBytes]
	payload[0] = r.op
	binary.LittleEndian.PutUint32(payload[1:5], uint32(len(r.key)))
	copy(payload[payloadPrefixBytes:], r.key)
	copy(payload[payloadPrefixBytes+len(r.key):], r.value)
	binary.LittleEndian.PutUint32(b[len(b)-trailerBytes:], crc32.ChecksumIEEE(payload))
	return b, nil
}

// readSegment reports the length of the valid prefix and whether EOF cuts a
// frame short. I/O errors and malformed complete frames are never called EOF.
// In particular an altered length cannot disguise corruption as a short tail:
// the complete header must pass its own CRC before its length is trusted.
func readSegment(path string, sealedBytes int64, visit func(record)) (int64, bool, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return 0, false, err
	}
	if !info.Mode().IsRegular() {
		return 0, false, fmt.Errorf("not a regular WAL file")
	}
	f, err := os.Open(path)
	if err != nil {
		return 0, false, err
	}
	defer f.Close()
	size := info.Size()
	if sealedBytes >= 0 && size != sealedBytes {
		return 0, false, fmt.Errorf("sealed size mismatch: expected %d bytes, found %d", sealedBytes, size)
	}
	var header [headerBytes]byte
	var crc [trailerBytes]byte
	var payload bytes.Buffer
	for offset := int64(0); offset < size; {
		remaining := size - offset
		if remaining < headerBytes {
			return offset, true, nil
		}
		if _, err := io.ReadFull(f, header[:]); err != nil {
			return 0, false, fmt.Errorf("read header at byte %d: %w", offset, err)
		}
		if string(header[:4]) != frameMagic || binary.LittleEndian.Uint32(header[8:]) != crc32.ChecksumIEEE(header[:8]) {
			return 0, false, fmt.Errorf("invalid WAL header or header checksum at byte %d", offset)
		}
		length := int64(binary.LittleEndian.Uint32(header[4:8]))
		if length < payloadPrefixBytes+1 || length > math.MaxInt {
			return 0, false, fmt.Errorf("invalid WAL payload length %d at byte %d", length, offset)
		}
		frameBytes := headerBytes + length + trailerBytes
		if remaining < frameBytes {
			return offset, true, nil
		}

		payload.Reset()
		if _, err := io.CopyN(&payload, f, length); err != nil {
			return 0, false, fmt.Errorf("read payload at byte %d: %w", offset, err)
		}
		if _, err := io.ReadFull(f, crc[:]); err != nil {
			return 0, false, fmt.Errorf("read checksum at byte %d: %w", offset, err)
		}
		data := payload.Bytes()
		if binary.LittleEndian.Uint32(crc[:]) != crc32.ChecksumIEEE(data) {
			return 0, false, fmt.Errorf("WAL payload checksum mismatch at byte %d", offset)
		}
		r, err := decodePayload(data)
		if err != nil {
			return 0, false, fmt.Errorf("invalid WAL record at byte %d: %w", offset, err)
		}
		visit(r)
		offset += frameBytes
	}
	return size, false, nil
}

func decodePayload(data []byte) (record, error) {
	op := data[0]
	keyBytes := int64(binary.LittleEndian.Uint32(data[1:5]))
	if (op != opPut && op != opDelete) || keyBytes == 0 || keyBytes > int64(len(data)-payloadPrefixBytes) {
		return record{}, fmt.Errorf("invalid opcode or key length")
	}
	key, value := data[payloadPrefixBytes:payloadPrefixBytes+keyBytes], data[payloadPrefixBytes+keyBytes:]
	if (op == opDelete && len(value) != 0) || !utf8.Valid(key) || !utf8.Valid(value) {
		return record{}, fmt.Errorf("invalid deletion or UTF-8 payload")
	}
	return record{op: op, key: string(key), value: string(value)}, nil
}
