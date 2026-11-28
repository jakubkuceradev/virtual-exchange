"""WebSocket protocol pieces without a network: fragments and sequences."""

import json

import pytest

from bot_runner.transport import Assembler, Message, Sequences, StreamLost


def envelope(part, parts, **fields):
    base = {
        "process_id": "p",
        "channel": "book",
        "type": "update",
        "sequence": 1,
        "commit_id": 1,
        "part": part,
        "parts": parts,
    }
    return json.dumps(base | fields)


def test_single_part_message():
    message = Assembler().feed(envelope(1, 1, payload=[1, 2]))
    assert message == Message("p", "book", "update", 1, 1, [1, 2])


def test_fragments_join_in_order():
    raw = json.dumps({"bids": [], "asks": [{"price": "1", "quantity": "2"}]})
    assembler = Assembler()
    assert assembler.feed(envelope(1, 2, payload_fragment=raw[:10])) is None
    message = assembler.feed(envelope(2, 2, payload_fragment=raw[10:]))
    assert message.payload == json.loads(raw)


def test_interrupted_bundle_is_lost():
    assembler = Assembler()
    assembler.feed(envelope(1, 2, payload_fragment="{"))
    with pytest.raises(StreamLost):
        assembler.feed(envelope(1, 1, payload=[], sequence=2))


def test_malformed_envelope_is_lost():
    with pytest.raises(StreamLost):
        Assembler().feed("not json")


def test_sequences_detect_gaps_and_stale_heartbeats():
    sequences = Sequences({"book": 5, "trades": 0})
    sequences.advance(Message("p", "book", "update", 6, 9, []))
    sequences.check({"book": 6, "trades": 0})
    with pytest.raises(StreamLost):
        sequences.advance(Message("p", "book", "update", 8, 10, []))
    with pytest.raises(StreamLost):
        sequences.check({"book": 6, "trades": 1})
