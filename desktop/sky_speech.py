import asyncio
from hashlib import sha256
import os
from pathlib import Path
from secrets import token_hex
from struct import unpack_from
from time import perf_counter

from fastapi import WebSocketDisconnect


PROTOCOL = "tabrin.speech.v1"
RATE = 16000
MODELS = {
    "decoder.onnx": "89b3088a9e20e1ef7f2e85ce1a3478afe6a9c4ac57369cabcc4beb8e95328ea0",
    "encoder.int8.onnx": "e0db705e94ec35d803b1df4f40cda23d064e1142977c80ab288430b109777a9d",
    "joiner.int8.onnx": "b55784b071ab7512eab4c7c44e4f5478284ef33c83562cc6a249b972515a31e5",
    "tokens.txt": "93bbbc0bae6b78c0bbb743d4aa9fded3bb5ff3aac5f0200e3a769a5a05e0fdf6",
}


def load_recognizer(path):
    import sherpa_onnx

    for name, digest in MODELS.items():
        file = path / name
        if file.stat().st_size > 32 * 1024 * 1024 or sha256(file.read_bytes()).hexdigest() != digest:
            raise ValueError()
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(path / "tokens.txt"), encoder=str(path / "encoder.int8.onnx"),
        decoder=str(path / "decoder.onnx"), joiner=str(path / "joiner.int8.onnx"),
        num_threads=2, sample_rate=RATE, feature_dim=80, enable_endpoint_detection=True,
        rule1_min_trailing_silence=4.0, rule2_min_trailing_silence=1.05, rule3_min_utterance_length=30,
    )


class Utterance:
    def __init__(self, recognizer):
        self.engine = recognizer
        self.stream = recognizer.create_stream()
        self.session = token_hex(12)
        self.seq = self.samples = 0
        self.end_ms = None
        self.text = ""
        self.done = False

    def decode(self, packet):
        import numpy as np

        if self.done:
            raise ValueError()
        if packet is None:
            self.stream.accept_waveform(RATE, np.zeros(6400, dtype=np.float32))
            self.stream.input_finished()
        else:
            if len(packet) not in range(6, 3205, 2) or unpack_from("<I", packet)[0] != self.seq + 1:
                raise ValueError()
            samples = np.frombuffer(packet, dtype="<i2", offset=4).astype(np.float32) / 32768
            if self.samples + len(samples) > 30 * RATE or self.seq >= 600:
                raise ValueError()
            self.seq += 1
            for index in range(0, len(samples), 160):
                block = samples[index:index+160]
                if np.mean(block * block) > 0.0001:
                    self.end_ms = round(1000 * (self.samples + index + len(block)) / RATE)
            self.samples += len(samples)
            self.stream.accept_waveform(RATE, samples)
        while self.engine.is_ready(self.stream):
            self.engine.decode_stream(self.stream)
        text = self.engine.get_result(self.stream).strip()
        self.done = packet is None or self.engine.is_endpoint(self.stream)
        if not text and self.done:
            return dict(type="error", error="no-speech")
        if not self.done and text == self.text:
            return None
        self.text = text
        return dict(type="final" if self.done else "partial", session=self.session, seq=self.seq,
                    at_ms=round(self.samples * 1000 / RATE), text=text, end_ms=self.end_ms)


class LocalSpeech:
    def __init__(self):
        self.engine = None
        self.busy = False

    async def start(self):
        model = os.environ.get("TABRIN_SPEECH_MODEL")
        if not model:
            return
        try:
            self.engine = await asyncio.to_thread(load_recognizer, Path(model))
        except Exception:
            self.engine = None

    async def listen(self, socket, origin):
        if (socket.headers.get("origin") != origin or "http://" + socket.headers.get("host", "") != origin
                or PROTOCOL not in socket.scope.get("subprotocols", [])):
            await socket.close(code=1008)
            return
        await socket.accept(subprotocol=PROTOCOL)
        acquired = False
        try:
            if self.engine is None or self.busy:
                await socket.send_json(dict(type="error", error="busy" if self.busy else "unavailable"))
                return
            self.busy = acquired = True
            session = Utterance(self.engine)
            await socket.send_json(dict(type="ready", session=session.session))
            started = perf_counter()
            while not session.done:
                incoming = await asyncio.wait_for(socket.receive(), 8)
                if incoming["type"] == "websocket.disconnect":
                    return
                if perf_counter() - started > 40:
                    raise TimeoutError()
                packet = incoming.get("bytes")
                if packet is None and incoming.get("text") != "finish":
                    raise ValueError()
                event = await asyncio.to_thread(session.decode, packet)
                if event:
                    await socket.send_json(event)
        except (ValueError, TimeoutError):
            await socket.send_json(dict(type="error", error="invalid"))
        except (WebSocketDisconnect, OSError):
            return
        except Exception:
            await socket.send_json(dict(type="error", error="unavailable"))
        finally:
            if acquired:
                self.busy = False
            try:
                await socket.close()
            except (RuntimeError, WebSocketDisconnect, OSError):
                pass
