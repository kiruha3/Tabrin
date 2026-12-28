import importlib.util
import struct
import unittest
from unittest.mock import AsyncMock, Mock, patch

from . import sky_speech as speech


def engine():
    recognizer = Mock()
    recognizer.is_ready.return_value = recognizer.is_endpoint.return_value = False
    recognizer.get_result.return_value = "тест"
    return recognizer


@unittest.skipUnless(importlib.util.find_spec("numpy"), "Для локального распознавания нужен numpy")
class PacketTests(unittest.TestCase):
    def setUp(self):
        self.engine = engine()
        self.session = speech.Utterance(self.engine)

    def test_partial_final_and_no_replay(self):
        chunk = struct.pack("<160h", *([1000] * 160))
        first = self.session.decode(struct.pack("<I", 1) + chunk + bytes(320))
        self.assertEqual((first["type"], first["end_ms"], first["at_ms"]), ("partial", 10, 20))
        self.assertIsNone(self.session.decode(struct.pack("<I", 2) + bytes(320)))
        last = self.session.decode(None)
        self.assertEqual(last["session"], first["session"])
        self.assertEqual((last["type"], last["seq"], last["end_ms"]), ("final", 2, 10))
        with self.assertRaises(ValueError):
            self.session.decode(None)
        self.session.stream.input_finished.assert_called_once()

    def test_invalid_length_order_and_duration(self):
        prefix = struct.pack("<I", 1)
        for packet in (prefix, prefix + bytes(3), prefix + bytes(3202), bytes(322)):
            with self.assertRaises(ValueError):
                self.session.decode(packet)
        self.session.decode(prefix + bytes(320))
        with self.assertRaises(ValueError):
            self.session.decode(prefix + bytes(320))
        self.session.samples = speech.RATE * 30
        with self.assertRaises(ValueError):
            self.session.decode(struct.pack("<I", 2) + bytes(2))

    def test_silence_never_becomes_a_command(self):
        self.engine.get_result.return_value = ""
        self.assertEqual(self.session.decode(None), {"type":"error", "error":"no-speech"})


class LocalTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = speech.LocalSpeech()
        self.server.engine = engine()
        self.origin = "http://127.0.0.1:8094"
        self.socket = AsyncMock()
        self.socket.headers = {"origin":self.origin, "host":"127.0.0.1:8094"}
        self.socket.scope = dict(subprotocols=[speech.PROTOCOL])

    async def test_only_same_origin_and_protocol(self):
        for key in ("host", "origin"):
            with patch.dict(self.socket.headers, {key:"other"}):
                await self.server.listen(self.socket, self.origin)
        self.socket.scope.clear()
        await self.server.listen(self.socket, self.origin)
        self.socket.accept.assert_not_awaited()
        self.assertEqual(self.socket.close.await_count, 3)

    async def test_busy_or_unavailable_keeps_existing_owner(self):
        self.server.busy = True
        await self.server.listen(self.socket, self.origin)
        self.assertTrue(self.server.busy)
        self.socket.send_json.assert_awaited_with(dict(type="error",error="busy"))
        self.server.busy = False
        self.server.engine = None
        await self.server.listen(self.socket, self.origin)
        self.socket.send_json.assert_awaited_with(dict(type="error",error="unavailable"))
        self.socket.receive.assert_not_awaited()

    async def test_disconnect_bad_message_and_timeout_release_session(self):
        self.socket.receive.side_effect = [dict(type="websocket.disconnect"),
                                           dict(type="websocket.receive",text="start"), TimeoutError()]
        for _ in range(3):
            await self.server.listen(self.socket, self.origin)
            self.assertFalse(self.server.busy)
        self.assertEqual(self.socket.close.await_count, 3)
        events = [entry.args[0] for entry in self.socket.send_json.await_args_list]
        self.assertEqual(len({event["session"] for event in events if event["type"]=="ready"}), 3)
        self.assertEqual([event["type"] for event in events], ["ready","ready","error","ready","error"])
