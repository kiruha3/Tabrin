import asyncio
import logging
from collections import OrderedDict

import torch
from dexter_server.server import LOG_FORMAT, download_model_dir, load_runner, read_key, serve_until_stopped
from transformers.models.qwen3_5.modeling_qwen3_5 import Qwen3_5GatedDeltaNet, torch_chunk_gated_delta_rule


class DeltaGraph:
    def __init__(self, inputs, stream):
        q, k, v = inputs[:3]
        reference, _ = torch_chunk_gated_delta_rule(*inputs, use_qk_l2norm_in_kernel=True)
        self.buffers = tuple(
            torch.empty_strided(t.shape, t.stride(), device=t.device, dtype=t.dtype).copy_(t)
            for t in inputs
        )
        self.state = q.new_zeros((q.size(0), k.size(2), k.size(3), v.size(3)), dtype=torch.float32)
        side = torch.cuda.Stream(device=q.device)
        side.wait_stream(stream)
        with torch.cuda.stream(side):
            def evaluate():
                return torch_chunk_gated_delta_rule(
                    *self.buffers, initial_state=self.state, use_qk_l2norm_in_kernel=True
                )[0]

            for _ in range(2):
                evaluate()
            self.graph = torch.cuda.CUDAGraph()
            with torch.cuda.graph(self.graph, stream=side):
                self.output = evaluate()
            self.graph.replay()
        stream.wait_stream(side)
        if not torch.equal(reference, self.output):
            raise RuntimeError("CUDA graph differs from original output")
        logging.info("Verified CUDA graph, query shape %s", tuple(q.shape))

    def replay(self, inputs):
        for dest, src in zip(self.buffers, inputs):
            dest.copy_(src)
        self.graph.replay()
        return self.output.clone(), None


class DeltaCache:
    def __init__(self):
        self.graphs = OrderedDict()

    def __call__(self, query, key, value, g, beta, **options):
        inputs = query, key, value, g, beta
        supported = dict(initial_state=None, output_final_state=False, use_qk_l2norm_in_kernel=True)
        if not query.is_cuda or torch.is_grad_enabled() or options != supported:
            return torch_chunk_gated_delta_rule(*inputs, **options)
        stream = torch.cuda.current_stream(query.device)
        signature = (
            stream.cuda_stream,
            torch.is_autocast_enabled("cuda"),
            torch.get_autocast_dtype("cuda"),
            tuple((t.shape, t.stride(), t.dtype, t.device) for t in inputs),
        )
        if signature in self.graphs:
            self.graphs.move_to_end(signature)
        else:
            if len(self.graphs) >= 4:
                self.graphs.popitem(last=False)
            try:
                self.graphs[signature] = DeltaGraph(inputs, stream)
            except RuntimeError as error:
                self.graphs[signature] = None
                logging.warning("CUDA graph disabled for this shape, using PyTorch: %s", error)
        graph = self.graphs.get(signature)
        if graph is None:
            return torch_chunk_gated_delta_rule(*inputs, **options)
        return graph.replay(inputs)


def main():
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    key = read_key()
    runner = load_runner(download_model_dir(), "cuda:0")
    graph = DeltaCache()
    count = 0
    for layer in runner.backend.policy.model.modules():
        if isinstance(layer, Qwen3_5GatedDeltaNet) and layer.chunk_gated_delta_rule is torch_chunk_gated_delta_rule:
            layer.chunk_gated_delta_rule = graph
            count += 1
    logging.info("Enabled CUDA graph for %d PyTorch layers", count)
    asyncio.run(serve_until_stopped(runner, key, "127.0.0.1", 8765))


if __name__ == "__main__":
    main()
