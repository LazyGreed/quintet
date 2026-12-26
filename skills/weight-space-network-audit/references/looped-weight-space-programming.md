# Looped Weight-Space Programming (LWSP)

Grounded in Elsayed et al. (Dec 2026), [Looped Weight-Space Programming: LLM-Written Transformers for Long Algorithmic Reasoning](https://arxiv.org/abs/2612.41432) (code: [mbzuai-oryx/LoopedWSP](https://github.com/mbzuai-oryx/LoopedWSP)). Use this reference under explicit `DIRECT_ONLY`, `AUTO_IMPROVE`, or `RESEARCH` authorization when synthesizing an algorithmic looped transformer from scratch or auditing an existing looped/recursive transformer.

## 1. Scope and evidence boundary

- **Admissible domain:** Deterministic tasks with a known step-by-step algorithm (graph search, BFS/shortest path, constraint propagation + backtracking, dynamic programming, formal parsing/rewriting, SAT, PDDL planning, game-tree search) where one repeated transformer block executes a single algorithmic step and larger inputs scale by loop count $R$ rather than parameter count.
- **Out of scope:** Open-ended natural language, noisy perceptual tasks without a known exact procedure, or claims of general language understanding from template-bound text parsers.
- **No gradient training:** Every tensor is set analytically by code (`write_weights.py`) with zero `.backward()`, optimizer updates, or label fitting.

## 2. Task-agnostic inference frame (anti-leakage contract)

Inference must stay completely task-agnostic so the algorithm lives in the weights, not in Python glue:

1. **Input & generic tokenizer (`tokenizer.py`):** Maps raw input text/grid to a sequence of tokens (tuples of non-negative integer fields within declared table sizes). Must run unchanged on arbitrary text and encode zero task logic (no parsing of grids, edges, clauses, stacks, or question templates).
2. **Embedding:** Sum of one lookup table per token field (e.g., character/type ID + analytic coordinate/index expansion).
3. **Looped block ($R$ times):** Fixed list of layers applied identically on every loop:
   - `h <- h + sum_heads softmax(Q K^T / sqrt(d_k) + mask) V W_O` (mask is `none` or `causal` per head; no normalization).
   - `h <- h + W2 ReLU(W1 h + b1) + b2`.
4. **Generic loop rule $R$:** Depends only on token count $n$ (e.g., $R = 2n$, $R = n + c$) or a fixed $R_{\max}$ declared in `network.json`.
5. **Readout (and optional decoding):** Linear map at each position followed by argmax over a declared output alphabet (including empty string `""`). For multi-token autoregressive outputs, append the argmax token and rerun (an exact KV cache is permitted only after verifying bit-for-bit parity with uncached decoding on DEV).

## 3. Constructive weight-space primitives

- **Exact quadratic-match QK addressing:** Embed each position/ID $x$ alongside $x^2$. Setting query $(2s\,x_{\text{target}}, -s, -sP)$ and key $(y, y^2, \text{penalty})$ yields attention score $-s(y - x_{\text{target}})^2 - sP\,\text{penalty} + \text{const}$ (e.g., $s \in [50, 100]$, $P \sim 10^4$), placing $1 - O(e^{-s})$ weight on the exact target while excluding wrong token types.
- **Flat binary snapping ($\tau$-gate):** Write binary state flags through $\tau(z) = \operatorname{ReLU}(z) - \operatorname{ReLU}(z - 1)$, which is flat at $0$ for $z \le 0$ and flat at $1$ for $z \ge 1$. Keep pre-activations well inside the flat margins (e.g., $\ge 1.5$ or $\le -0.5$) so $O(e^{-s})$ softmax leak and rounding noise are absorbed every loop instead of compounding.
- **Bounded modular state:** Replace unbounded counters with fixed-width modular state when local order suffices (e.g., BFS distance modulo 3 using three binary channels $m_0, m_1, m_2$, since neighboring grid cells satisfy $|d(n)-d(c)|=1$ so $d(n) \equiv d(c)-1 \pmod 3$ uniquely identifies closer neighbors regardless of grid size).
- **Per-loop scratch reset:** Because residual attention adds into scratch channels on every pass, erase scratch dimensions once per loop after their last read via $s \leftarrow s - \operatorname{ReLU}(s) + \operatorname{ReLU}(-s) = 0$.
- **Backtracking vs. stateless prefix recovery:** For search with guesses (e.g., Sudoku, 3-SAT), allocate explicit saved-state stack slots in the residual stream and restore on contradiction. For long deterministic execution (e.g., Tower of Hanoi), recomputing current state from the emitted move prefix via causal attention prevents state-drift accumulation over $10^6+$ steps.
- **Loop-vs-width trade-off:** Stacking $k$ copies of a step inside the looped block cuts required loop count $R$ by $k\times$ at the cost of $k\times$ block weights (useful under hard loop caps or latency/FLOPs budgets).

## 4. Mandatory verification gates

Do not promote a synthesized or audited looped transformer until every applicable gate passes on the frozen exported artifact (`network.json`, `weights.npz`, `tokenizer.py`, `write_weights.py`, `EXPLAIN.md`):

1. **Fixed-point / anti-overthinking gate:** Verify identical readout at $R_{\min}$, $2 R_{\min}$, and $4 R_{\min}$ (at every decoding step if autoregressive). Extra loops must preserve the converged state rather than degrading it (catches overthinking collapse common in gradient-trained looped models).
2. **Runner & tokenizer isolation audit:** Confirm no task-specific control flow, search, parsing, or counter logic exists in Python inference, tokenizer, or readout.
3. **Out-of-range size generalization & explicit ceiling table:** Separate the checking range (DEV) from larger test sizes, and publish every hard capacity ceiling:
   - Embedding/position table bounds (and whether tables regenerate analytically for larger inputs).
   - Loop budget $R_{\max}$ and failure behavior when exceeded (early stopping can emit a plausible-looking wrong output rather than an error).
   - Saved-state stack / memory slot capacity and overflow behavior.
   - Context window and FLOPs/memory budget per prompt.
4. **Precision & softmax backend parity:** Verify identical outputs across `numpy` (fp64) and target runtime (`torch32` / `torch64`, TF32 off). Explicitly test whether fp32 drifts over long loop horizons (e.g., $10^6$-step rollouts can require fp64) and whether standard-library softmax degrades high-scale attention compared to high-precision softmax (e.g., BBEH Web of Lies drops 180/180 to 139/180 under standard-library softmax).
5. **Format-sensitivity / template-brittleness probe (mandatory for text-reading models):** On fresh synthetic items preserving the underlying problem and answer, test: (a) renamed entities, (b) reordered statements or starting option lists, (c) line-break/layout changes, and (d) paraphrased wording. Report every fragility explicitly (e.g., Table 9 of arXiv:2612.41432) rather than overclaiming general natural-language robustness.
6. **Single-shot locked TEST & DEV ledger discipline:** Cap full DEV evaluations (e.g., $\le 20$ logged runs; component unit tests on self-authored synthetic inputs do not count). Never inspect TEST items; freeze weights and run TEST exactly once.

## 5. Interpretability-by-construction & blind weight reading

- Record a complete residual-channel layout table and per-head/MLP specification (`EXPLAIN.md`) before or alongside weight generation, then verify intermediate loop states against the reference algorithm on DEV.
- Constructed looped transformers provide known-ground-truth testbeds for mechanistic interpretability and blind weight-reading rubrics (fresh sessions given only `weights.npz` + `ARCH.md` recovered 11/11 rubric points on the 35-channel maze transformer).
- **Evidence boundary:** Clean readability holds because channel semantics were assigned before setting weights; passing a blind-reading or circuit-discovery test on a constructed looped transformer does not establish that the same method recovers polysemantic circuits in gradient-trained models.
