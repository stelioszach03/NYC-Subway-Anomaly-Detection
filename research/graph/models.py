"""Small direct multi-horizon PyTorch models, with explicit message operators."""

from __future__ import annotations
import numpy as np
import torch
from torch import nn

NEURAL = ("temporal", "stgcn", "dcrnn", "wave_fixed", "graph_wavenet")
HISTORY = 8


def operators(n, edges, weight):
    """A[i,j] means that an edge leads from i to j."""
    a = np.zeros((n, n), np.float32)
    np.add.at(a, (edges[0], edges[1]), weight)
    np.fill_diagonal(a, 0)

    def walk(m):
        sums = m.sum(1, keepdims=True)
        return m / np.where(sums == 0, 1, sums)

    sym = np.maximum(a, a.T) + np.eye(n, dtype=np.float32)
    inv = sym.sum(1) ** -0.5
    return [
        torch.tensor(m, dtype=torch.float32) for m in (sym * inv[:, None] * inv[None, :], walk(a), walk(a.T))
    ]


class Gate(nn.Module):
    """Causal temporal convolution via concatenated lag taps and a shared affine map."""

    def __init__(self, width, taps=2, dilation=1, wave=False):
        super().__init__()
        self.affine = nn.Linear(width * taps, width * 2)
        self.lags = tuple(range(0, taps * dilation, dilation))
        self.wave = wave

    def forward(self, x):
        length = x.shape[1] - self.lags[-1]
        a, b = self.affine(torch.cat([x[:, i : i + length] for i in self.lags], -1)).chunk(2, -1)
        activation = torch.tanh(a) if self.wave else a + x[:, -length:]
        return activation * torch.sigmoid(b)


class SpatialTemporal(nn.Module):
    """Two temporal GLU / first-order graph / temporal GLU blocks."""

    def __init__(self, width, graph):
        super().__init__()
        self.register_buffer("support", graph)
        self.pre = nn.ModuleList([Gate(width, 3), Gate(width, 2)])
        self.post = nn.ModuleList([Gate(width, 3), Gate(width, 3)])
        self.spatial = nn.ModuleList(nn.Linear(width * 2, width) for _ in range(2))
        self.norm = nn.ModuleList(nn.LayerNorm(width) for _ in range(2))

    def forward(self, x):
        for gate, conv, post, norm in zip(self.pre, self.spatial, self.post, self.norm):
            z = gate(x)
            message = self.support @ z
            out = post(z + torch.relu(conv(torch.cat([z, message], -1))))
            x = norm(out + x[:, -out.shape[1] :])
        return x[:, -1]


class DiffusionGRU(nn.Module):
    """One diffusion-convolution GRU encoder, K=1 in each direction, direct output."""

    def __init__(self, width, forward, reverse):
        super().__init__()
        self.register_buffer("out_walk", forward)
        self.register_buffer("in_walk", reverse)
        self.gates = nn.Linear(6 * width, 2 * width)
        self.candidate = nn.Linear(6 * width, width)

    def diffuse(self, x):
        return torch.cat([x, self.out_walk @ x, self.in_walk @ x], -1)

    def forward(self, x):
        h = torch.zeros_like(x[:, 0])
        for step in x.unbind(1):
            context = self.diffuse(torch.cat([step, h], -1))
            reset, keep = torch.sigmoid(self.gates(context)).chunk(2, -1)
            proposal = self.candidate(self.diffuse(torch.cat([step, reset * h], -1)))
            h = keep * h + (1 - keep) * torch.tanh(proposal)
        return h


class Wave(nn.Module):
    """Dilated gated residual blocks, static diffusion, optional learned support and skips."""

    def __init__(self, width, forward, reverse, allowed, adaptive):
        super().__init__()
        self.register_buffer("out_walk", forward)
        self.register_buffer("in_walk", reverse)
        self.register_buffer("allowed", torch.as_tensor(allowed, dtype=torch.bool))
        self.gates = nn.ModuleList(Gate(width, dilation=d, wave=True) for d in (1, 2, 4))
        self.mix = nn.ModuleList(nn.Linear(width * 4, width) for _ in self.gates)
        self.skip = nn.ModuleList(nn.Linear(width, width) for _ in self.gates)
        self.norm = nn.ModuleList(nn.LayerNorm(width) for _ in self.gates)
        self.adaptive = adaptive
        if adaptive:
            n = len(forward)
            self.left = nn.Parameter(torch.randn(n, 6) * 0.3)
            self.right = nn.Parameter(torch.randn(6, n) * 0.3)

    def learned(self):
        if not self.adaptive:
            return None
        logits = torch.relu(self.left @ self.right)
        return torch.softmax(logits.masked_fill(~self.allowed, -torch.inf), -1)

    def forward(self, x):
        learned = self.learned()
        total = 0
        for gate, conv, skip, norm in zip(self.gates, self.mix, self.skip, self.norm):
            z = gate(x)
            aux = z if learned is None else learned @ z
            spatial = conv(torch.cat([z, self.out_walk @ z, self.in_walk @ z, aux], -1))
            x = norm(x[:, -z.shape[1] :] + spatial)
            total = total + skip(x[:, -1])
        return total


class Forecaster(nn.Module):
    def __init__(self, name, feature_count, supports, allowed, width=12):
        super().__init__()
        self.project = nn.Linear(feature_count, width)
        sym, fwd, rev = supports
        if name in ("stgcn", "temporal"):
            self.block = SpatialTemporal(width, sym if name == "stgcn" else torch.eye(len(sym)))
        elif name == "dcrnn":
            self.block = DiffusionGRU(width, fwd, rev)
        elif name in ("wave_fixed", "graph_wavenet"):
            self.block = Wave(width, fwd, rev, allowed, name == "graph_wavenet")
        else:
            raise ValueError("Unknown model")
        self.readout = nn.Sequential(nn.Linear(width, width), nn.SiLU(), nn.Linear(width, 2))

    def forward(self, x):
        return self.readout(self.block(self.project(x)))
