"""Train unified early-exit value, deep value and root policy heads for C# inference."""

import argparse
from collections import Counter
from itertools import chain
import json
from pathlib import Path
from typing import NamedTuple

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from train_meta_net import (
    auc_np,
    board_attributes,
    compute_hierarchical_matchup_offsets,
    compute_td_lambda_targets,
    effect_attributes,
    hand_attributes,
    logloss_np,
    predict_teacher_ensemble,
)
from train_meta_transformer import extract_dense, fit_1d_anchor
from train_policy_delta import action_targets, loss_terms, masked_mean, validation_metrics, verification_sample


EMB_DIM, D_MODEL, N_HEADS, FFN_DIM, LAYERS = 32, 64, 4, 128, 2
FAST_H1, FAST_H2, POLICY_HIDDEN, LN_EPS = 128, 64, 64, 1e-5
DENSE_BASE_DIM, FAST_DENSE_BASE_DIM, ACTION_DIM = 79, 64, 12
GLOBAL_RULES = slice(DENSE_BASE_DIM, None)
REPLY_SCORE = 64

BOARD_V63_FIELDS = ("Damaged", "MaxHp", "CanAttack", "Dormant", "Silenced", "Immune")


class FeatureSchema(NamedTuple):
    board_attr_dim: int
    effect_attr_dim: int
    global_rules_dim: int


V62_SCHEMA = FeatureSchema(14, 7, 12)
V63_SCHEMA = FeatureSchema(20, 10, 20)


def board_attributes_v63(atom):
    return board_attributes(atom, True) + tuple(atom.get(key, 0.0) for key in BOARD_V63_FIELDS)


TOKEN_ZONES = ("Hand", "OwnBoard", "EnemyBoard", "OwnEffects", "EnemyEffects")
EFFECT_ZONES = ("OwnEffects", "EnemyEffects")
COUNT_GROUPS = ("OwnDeck", "OppPlayed")
SOURCE_ZONES = ("Hand", "OwnBoard", "OwnEffects")
TARGET_ZONES = ("EnemyBoard", "OwnBoard", "Hand", "EnemyEffects")
ACTION_TYPES = {
    "PLAY_CARD": 0,
    "ATTACK": 1,
    "MINION_ATTACK": 1,
    "HERO_ATTACK": 2,
    "HERO_POWER": 3,
    "CHOOSE": 4,
    "END_TURN": 5,
    "ACTIVATE_OLD_GOD": 6,
    "TRADE": 7,
    "TRADE_CARD": 7,
    "LOCATION": 8,
    "USE_LOCATION": 8,
}


def token_atoms(sample, zone, schema):
    atoms = sample.get(zone) or []
    if schema == V62_SCHEMA and zone in EFFECT_ZONES:
        # C# omits extended effects entirely, including from policy token matching.
        return [atom for atom in atoms if int(atom.get("Kind", 0)) < schema.effect_attr_dim - 2]
    return atoms


def iter_games(dirs, weights):
    for i, directory in enumerate(dirs):
        weight = weights[i] if i < len(weights) else 1.0
        with (Path(directory) / "games.jsonl").open(encoding="utf-8") as games:
            for line in games:
                if line.strip():
                    game = json.loads(line)
                    if game["Winner"] >= 0:
                        yield game, weight, int(game["Seed"]) % 20 < 17


def load_eot(dirs, weights):
    samples, outcomes, rec_w, is_train, trajectories = [], [], [], [], []
    for game_uid, (game, weight, train) in enumerate(iter_games(dirs, weights)):
        winner = game["Winner"]
        for sample in game.get("Samples", []):
            if sample.get("IsRoot") or int(sample["Turn"]) < 0:
                continue
            seat, turn = int(sample["Seat"]), int(sample["Turn"])
            samples.append(sample)
            outcomes.append(1.0 if winner == seat else 0.5 if winner == 0 else 0.0)
            rec_w.append(weight)
            is_train.append(train)
            trajectories.append((game_uid, seat, turn))
    return (
        samples,
        np.asarray(outcomes, dtype=np.float32),
        np.asarray(rec_w, dtype=np.float32),
        np.asarray(is_train, dtype=bool),
        trajectories,
    )


def load_root(dirs, weights, *, with_outcomes=False):
    train, val = [], []
    for game, weight, is_train in iter_games(dirs, weights):
        split = train if is_train else val
        for sample in game.get("Samples", []):
            if len(sample.get("MctsPolicy") or []) < 2:
                continue
            row = (sample, weight)
            if with_outcomes:
                winner, seat = game["Winner"], int(sample["Seat"])
                outcome = 1.0 if winner == seat else 0.5 if winner == 0 else 0.0
                row += (outcome,)
            split.append(row)
    if not train or not val:
        raise ValueError("Need at least one eligible Root sample in each seed split.")
    return train, val


def build_vocab(samples, min_freq=2, *, schema=V63_SCHEMA):
    counts = Counter()
    for sample in samples:
        for key in TOKEN_ZONES:
            counts.update(atom["Id"] for atom in token_atoms(sample, key, schema) if atom["Id"])
        for key in COUNT_GROUPS:
            for atom in sample.get(key) or []:
                if atom["Id"]:
                    counts[atom["Id"]] += max(0, int(atom["Count"]))
        for entry in sample.get("MctsPolicy") or []:
            for key in ("SourceCardId", "TargetCardId"):
                if entry.get(key):
                    counts[entry[key]] += 1
    vocab = {"<UNK>": 0}
    for card_id in sorted(counts):
        if card_id not in vocab and counts[card_id] >= min_freq:
            vocab[card_id] = len(vocab)
    return vocab


def dense_features(samples, schema=V63_SCHEMA):
    dense_dim = DENSE_BASE_DIM + schema.global_rules_dim
    rows = []
    for sample in samples:
        dense = extract_dense(sample, use_temporal=True, use_v6=True)
        rules = sample.get("GlobalRules12") or []
        dense.extend(float(np.clip(v, -50.0, 50.0)) for v in rules[12:schema.global_rules_dim])
        dense.extend([0.0] * (dense_dim - len(dense)))
        rows.append(dense)
    return np.asarray(rows, dtype=np.float32)


class PackedSamples:
    def __init__(self, samples, vocab, dense, schema=V63_SCHEMA):
        self.size = len(samples)
        self.schema = schema
        self.dense = torch.from_numpy(dense)
        board_attrs = board_attributes_v63 if schema == V63_SCHEMA else lambda atom: board_attributes(atom, True)

        def effect_attrs(atom):
            return effect_attributes(atom, schema.effect_attr_dim - 2)

        token_specs = (
            (9, lambda atom: hand_attributes(atom, 9, include_playable=True)),
            (schema.board_attr_dim, board_attrs),
            (schema.board_attr_dim, board_attrs),
            (schema.effect_attr_dim, effect_attrs),
            (schema.effect_attr_dim, effect_attrs),
        )
        self.tokens = tuple(
            self.pack_group([token_atoms(sample, key, schema) for sample in samples], vocab, width, attrs)
            for key, (width, attrs) in zip(TOKEN_ZONES, token_specs)
        )
        self.counts = tuple(
            self.pack_group([sample.get(key) or [] for sample in samples], vocab) for key in COUNT_GROUPS
        )
        self.token_starts = {}
        start = 1  # CLS occupies index zero.
        for key, (ids, _, _) in zip(TOKEN_ZONES, self.tokens):
            self.token_starts[key] = start
            start += ids.shape[1]

    @staticmethod
    def pack_group(rows, vocab, width=0, attrs=None):
        shape = (len(rows), max(1, max(map(len, rows))))
        ids = np.zeros(shape, dtype=np.int64)
        if attrs is not None:
            features = np.zeros((*shape, width), dtype=np.float32)
            mask = np.zeros(shape, dtype=bool)
            for i, row in enumerate(rows):
                for j, atom in enumerate(row):
                    ids[i, j] = vocab.get(atom["Id"], 0)
                    features[i, j] = attrs(atom)
                    mask[i, j] = True
            return tuple(map(torch.from_numpy, (ids, features, mask)))

        weights = np.zeros(shape, dtype=np.float32)
        for i, row in enumerate(rows):
            for j, atom in enumerate(row):
                ids[i, j] = vocab.get(atom["Id"], 0)
                weights[i, j] = max(0, int(atom["Count"]))
        return torch.from_numpy(ids), torch.from_numpy(weights)

    def inputs(self, idx, device):
        tokens = tuple(tuple(t[idx].to(device) for t in group) for group in self.tokens)
        counts = tuple(tuple(t[idx].to(device) for t in group) for group in self.counts)
        return self.dense[idx].to(device), tokens, counts


class PackedPolicy(PackedSamples):
    def __init__(self, samples, vocab, dense, schema=V63_SCHEMA):
        super().__init__(samples, vocab, dense, schema)
        shape = (self.size, max(len(s["MctsPolicy"]) for s in samples))
        ids = np.zeros((*shape, 2), dtype=np.int64)
        positions = np.zeros_like(ids)
        present = np.zeros_like(ids, dtype=bool)
        features = np.zeros((*shape, ACTION_DIM), dtype=np.float32)
        mask = np.zeros(shape, dtype=bool)
        prob = np.zeros(shape, dtype=np.float32)
        delta = np.zeros_like(prob)
        visited = np.zeros_like(mask)

        for i, sample in enumerate(samples):
            policy = sample["MctsPolicy"]
            n = len(policy)
            mask[i, :n] = True
            prob[i, :n], delta[i, :n], visited[i, :n] = action_targets(policy)
            # Match raw IDs, so distinct rare cards in <UNK> cannot alias.
            source = self.first_positions(sample, SOURCE_ZONES)
            target = self.first_positions(sample, TARGET_ZONES)
            for j, entry in enumerate(policy):
                src_id = entry.get("SourceCardId")
                tgt_id = entry.get("TargetCardId")
                for side, (card_id, lookup) in enumerate(((src_id, source), (tgt_id, target))):
                    if card_id:
                        ids[i, j, side] = vocab.get(card_id, 0)
                        positions[i, j, side] = lookup.get(card_id, 0)
                        present[i, j, side] = True
                features[i, j, ACTION_TYPES.get(entry.get("ActionType"), 9)] = 1.0
                features[i, j, 10] = bool(tgt_id)
                choice = int(entry.get("ChooseOne", -1))
                if choice >= 0:
                    features[i, j, 11] = (choice + 1.0) / 4.0
        self.actions = tuple(map(torch.from_numpy, (ids, positions, present, features)))
        self.targets = tuple(map(torch.from_numpy, (mask, prob, visited, delta)))

    def first_positions(self, sample, zone_order):
        positions = {}
        for zone in zone_order:
            for j, atom in enumerate(token_atoms(sample, zone, self.schema), self.token_starts[zone]):
                positions.setdefault(atom["Id"], j)
        return positions

    def inputs(self, idx, device):
        return (*super().inputs(idx, device), tuple(t[idx].to(device) for t in self.actions))


class PreLNBlock(nn.Module):
    def __init__(self, d_model=D_MODEL, n_heads=N_HEADS, ffn_dim=FFN_DIM, *, dropout=0.0):
        super().__init__()
        self.d_model = d_model
        self.n_heads = n_heads
        self.ffn_dim = ffn_dim
        self.ln1 = nn.LayerNorm(self.d_model, eps=LN_EPS)
        self.qkv = nn.Linear(self.d_model, 3 * self.d_model)
        self.out = nn.Linear(self.d_model, self.d_model)
        self.ln2 = nn.LayerNorm(self.d_model, eps=LN_EPS)
        self.ffn1 = nn.Linear(self.d_model, self.ffn_dim)
        self.ffn2 = nn.Linear(self.ffn_dim, self.d_model)
        self.dropout = nn.Dropout(dropout) if dropout else nn.Identity()

    def forward(self, x, mask):
        batch, length, _ = x.shape
        head_dim = self.d_model // self.n_heads
        qkv = self.qkv(self.ln1(x)).view(batch, length, 3, self.n_heads, head_dim)
        q, k, v = qkv.permute(2, 0, 3, 1, 4).unbind(0)
        att = (q @ k.transpose(-2, -1)) * (head_dim ** -0.5)
        att = att.masked_fill(~mask[:, None, None, :], -torch.inf)
        ctx = (att.softmax(dim=-1) @ v).transpose(1, 2).reshape(batch, length, self.d_model)
        x = x + self.dropout(self.out(ctx))
        hidden = self.dropout(F.gelu(self.ffn1(self.ln2(x)), approximate="tanh"))
        return x + self.dropout(self.ffn2(hidden))


class UniStoneNet(nn.Module):
    def __init__(
        self, vocab_size, board_id_dropout=0.08, emb_dim=EMB_DIM, d_model=D_MODEL,
        n_heads=N_HEADS, ffn_dim=FFN_DIM, layers=LAYERS, fast_h1=FAST_H1,
        fast_h2=FAST_H2, policy_hidden=POLICY_HIDDEN, *, schema=V63_SCHEMA,
    ):
        super().__init__()
        self.board_id_dropout = board_id_dropout
        self.emb_dim = emb_dim
        self.d_model = d_model
        self.n_heads = n_heads
        self.ffn_dim = ffn_dim
        self.layers = layers
        self.fast_h1 = fast_h1
        self.fast_h2 = fast_h2
        self.policy_hidden = policy_hidden
        self.global_rules_dim = schema.global_rules_dim
        self.fast_input_dim = FAST_DENSE_BASE_DIM + self.global_rules_dim + 10 * emb_dim
        self.card_emb = nn.Embedding(vocab_size, emb_dim)
        self.hand_attr = nn.Linear(9, emb_dim)
        self.board_attr = nn.Linear(schema.board_attr_dim, emb_dim)
        self.effect_attr = nn.Linear(schema.effect_attr_dim, emb_dim)
        self.fast_ln = nn.LayerNorm(self.fast_input_dim, eps=LN_EPS)
        self.fast_fc1 = nn.Linear(self.fast_input_dim, fast_h1)
        self.fast_fc2 = nn.Linear(fast_h1, fast_h2)
        self.fast_val = nn.Linear(fast_h2, 1)
        self.opp_reply = nn.Linear(fast_h2, 1)
        self.cls_proj = nn.Linear(DENSE_BASE_DIM + self.global_rules_dim + 2 * emb_dim, d_model)
        self.tok_proj = nn.Linear(emb_dim, d_model)
        self.zone_emb = nn.Embedding(6, d_model)
        self.blocks = nn.ModuleList(PreLNBlock(d_model, n_heads, ffn_dim) for _ in range(layers))
        self.ln_out = nn.LayerNorm(d_model, eps=LN_EPS)
        self.deep_val = nn.Linear(d_model, 1)
        self.pol_act = nn.Linear(ACTION_DIM + 2 * d_model, policy_hidden)
        self.pol_head1 = nn.Linear(d_model + policy_hidden, policy_hidden)
        self.pol_head2 = nn.Linear(policy_hidden, 1)

    def embed_groups(self, tokens):
        projections = (self.hand_attr, self.board_attr, self.board_attr, self.effect_attr, self.effect_attr)
        groups = []
        for zone, (projection, (ids, attrs, mask)) in enumerate(zip(projections, tokens), 1):
            if zone in (2, 3) and self.training and self.board_id_dropout > 0:
                drop = torch.rand_like(ids, dtype=torch.float32) < self.board_id_dropout
                ids = ids.masked_fill(drop, 0)
            groups.append((self.card_emb(ids) + projection(attrs), mask))
        return groups

    def pool_counts(self, group):
        ids, weights = group
        total = weights.sum(dim=1, keepdim=True).clamp_min(1.0)
        return (self.card_emb(ids) * weights.unsqueeze(-1)).sum(dim=1) / total

    def fast_heads(self, dense, groups, count_means):
        pools = []
        for zone, (emb, mask) in enumerate(groups, 1):
            valid = mask.unsqueeze(-1)
            n = mask.sum(dim=1, keepdim=True).clamp_min(1).to(emb.dtype)
            norm = n.sqrt() if zone in (2, 3) else n
            pools.append(emb.masked_fill(~valid, 0.0).sum(dim=1) / norm)
            if zone <= 3:
                maximum = emb.masked_fill(~valid, -torch.inf).amax(dim=1)
                pools.append(maximum.masked_fill(~mask.any(dim=1, keepdim=True), 0.0))
        fast_in = torch.cat((dense[:, :FAST_DENSE_BASE_DIM], dense[:, GLOBAL_RULES], *pools, *count_means), dim=-1)
        h1 = F.relu(self.fast_fc1(self.fast_ln(fast_in)))
        h2 = F.relu(self.fast_fc2(h1))
        return self.fast_val(h2).squeeze(-1), self.opp_reply(h2).squeeze(-1)

    def encode(self, dense, groups, count_means):
        cls = self.cls_proj(torch.cat((dense, *count_means), dim=-1)) + self.zone_emb.weight[0]
        tokens = [cls.unsqueeze(1)]
        masks = [torch.ones_like(dense[:, :1], dtype=torch.bool)]
        for zone, (emb, mask) in enumerate(groups, 1):
            tokens.append(self.tok_proj(emb) + self.zone_emb.weight[zone])
            masks.append(mask)
        x = torch.cat(tokens, dim=1)
        valid = torch.cat(masks, dim=1)
        for block in self.blocks:
            x = block(x, valid)
        return self.ln_out(x).masked_fill(~valid.unsqueeze(-1), 0.0)

    def policy_head(self, tok_out, actions):
        ids, positions, present, features = actions
        rows = torch.arange(tok_out.shape[0], device=tok_out.device)[:, None, None]
        matched = tok_out[rows, positions]
        fallback = self.tok_proj(self.card_emb(ids))
        context = torch.where(positions.unsqueeze(-1) != 0, matched, fallback)
        src_ctx, tgt_ctx = context.masked_fill(~present.unsqueeze(-1), 0.0).unbind(dim=2)
        act_h = F.relu(self.pol_act(torch.cat((features, src_ctx, tgt_ctx), dim=-1)))
        cls = tok_out[:, :1, :].expand(-1, act_h.shape[1], -1)
        h_p = F.relu(self.pol_head1(torch.cat((cls, act_h), dim=-1)))
        return self.pol_head2(h_p).squeeze(-1)

    def forward(self, dense, tokens, counts, actions=None, *, fast_only=False):
        groups = self.embed_groups(tokens)
        count_means = tuple(self.pool_counts(group) for group in counts)
        if fast_only:
            return self.fast_heads(dense, groups, count_means)
        tok_out = self.encode(dense, groups, count_means)
        if actions is not None:
            return self.policy_head(tok_out, actions)
        fast, reply = self.fast_heads(dense, groups, count_means)
        return fast, reply, self.deep_val(tok_out[:, 0, :]).squeeze(-1)


def value_loss(pred, target, weights, offset, later, reply, anchor, args):
    fast, reply_pred, deep = pred
    fast_bce = F.binary_cross_entropy_with_logits(fast + offset, target, reduction="none")
    turn_weight = torch.where(later, 1.0, args.turn0_weight)
    fast_loss = (fast_bce * weights * turn_weight).mean()

    deep_logit = anchor + deep
    deep_bce = F.binary_cross_entropy_with_logits(deep_logit + offset, target, reduction="none")
    deep_loss = masked_mean(deep_bce * weights, later)
    distill = masked_mean((fast - deep_logit.detach()).square() * weights, later)
    reply_loss = (F.smooth_l1_loss(reply_pred, reply, reduction="none") * weights).mean()
    return fast_loss + deep_loss + args.distill_weight * distill + args.reply_aux_weight * reply_loss


def policy_loss(pred, weights, targets, args, root_outcome=None):
    act_mask, prob, visited, delta = targets
    ce, delta_err, _ = loss_terms(pred, act_mask, prob, visited, delta)
    if root_outcome is not None and args.awr_beta > 0:
        awr = ((root_outcome - 0.5) / args.awr_beta).clamp(-1.5, 1.5).exp()
        ce = ce * (awr / awr.mean())
    huber = F.smooth_l1_loss(delta_err, torch.zeros_like(delta_err), reduction="none")
    return (
        args.policy_weight * (ce * weights).mean()
        + args.delta_weight * masked_mean(huber * weights[:, None], visited)
    )


def export_model(model, vocab, mean, std, slope, bias, path):
    def flat(tensor):
        return tensor.detach().cpu().reshape(-1).tolist()

    def layers(module, linear=(), norms=(), *, scalar_biases=()):
        tensors = {}
        for prefix, name in linear:
            layer = getattr(module, name)
            tensors[prefix + "W"] = flat(layer.weight)
            tensors[prefix + "B"] = float(layer.bias.item()) if name in scalar_biases else flat(layer.bias)
        for prefix, name in norms:
            layer = getattr(module, name)
            tensors[prefix + "Gamma"], tensors[prefix + "Beta"] = flat(layer.weight), flat(layer.bias)
        return tensors

    obj = {
        "AnchorSlope": slope,
        "AnchorBias": bias,
        "Blend": 0.85,
        "EmbDim": model.emb_dim,
        "DModel": model.d_model,
        "NHeads": model.n_heads,
        "FfnDim": model.ffn_dim,
        "FastH1": model.fast_h1,
        "FastH2": model.fast_h2,
        "PolicyHidden": model.policy_hidden,
        "BoardAttrDim": model.board_attr.in_features,
        "EffectAttrDim": model.effect_attr.in_features,
        "GlobalRulesDim": model.global_rules_dim,
        "LnEps": LN_EPS,
        "Vocab": vocab,
        "CardEmb": flat(model.card_emb.weight),
        "DenseMean": mean.tolist(),
        "DenseStd": std.tolist(),
        "ZoneEmb": flat(model.zone_emb.weight),
        "Blocks": [
            layers(block, (("Qkv", "qkv"), ("Out", "out"), ("Ffn1", "ffn1"), ("Ffn2", "ffn2")),
                   (("Ln1", "ln1"), ("Ln2", "ln2")))
            for block in model.blocks
        ],
    }
    obj.update(layers(
        model,
        (
            ("HandAttr", "hand_attr"), ("BoardAttr", "board_attr"), ("EffectAttr", "effect_attr"),
            ("FastFc1", "fast_fc1"), ("FastFc2", "fast_fc2"), ("FastVal", "fast_val"),
            ("OppReply", "opp_reply"), ("ClsProj", "cls_proj"), ("TokProj", "tok_proj"),
            ("DeepVal", "deep_val"), ("PolAct", "pol_act"), ("PolHead1", "pol_head1"), ("PolHead2", "pol_head2"),
        ),
        (("FastLn", "fast_ln"), ("LnOut", "ln_out")),
        scalar_biases=("fast_val", "opp_reply", "deep_val", "pol_head2"),
    ))
    path.write_text(json.dumps(obj, allow_nan=False), encoding="utf-8")


@torch.inference_mode()
def predict(model, eot, root, batch_size, device):
    model.eval()
    value_batches = [
        tuple(t.cpu() for t in model(*eot.inputs(slice(start, start + batch_size), device)))
        for start in range(0, eot.size, batch_size)
    ]
    policy = torch.cat([
        model(*root.inputs(slice(start, start + batch_size), device)).cpu()
        for start in range(0, root.size, batch_size)
    ])
    return (*map(torch.cat, zip(*value_batches)), policy)


def evaluate(pred, value_targets, policy_targets):
    fast, reply_pred, deep, policy = pred
    outcomes, offset, later, reply, anchor = value_targets
    fast_logit = fast + offset
    deep_logit = (anchor + deep + offset)[later]
    metrics = {
        "fast_logloss": logloss_np(fast_logit.sigmoid().numpy(), outcomes.numpy()),
        "fast_auc": auc_np(outcomes.numpy(), fast_logit.numpy()),
        "deep_logloss": logloss_np(deep_logit.sigmoid().numpy(), outcomes[later].numpy()),
        "deep_auc": auc_np(outcomes[later].numpy(), deep_logit.numpy()),
        "opp_reply_mae": (reply_pred - reply).abs().mean().item(),
        **validation_metrics(policy, *policy_targets),
    }
    mask, prob, visited, delta = policy_targets
    _, err, _ = loss_terms(policy, mask, prob, visited, delta)
    penalty = F.smooth_l1_loss(err, torch.zeros_like(err), reduction="none")
    metrics["val_delta_huber"] = masked_mean(penalty, visited).item()
    return metrics


def train_seed(
    seed, vocab, eot, eot_targets, root, root_weights, val_eot, val_root, val_targets, args, device,
    *, card_text=None, root_outcome=None,
):
    torch.manual_seed(100 + seed * 101)
    model = UniStoneNet(
        len(vocab), args.board_id_dropout, emb_dim=args.emb_dim, d_model=args.d_model,
        n_heads=args.n_heads, ffn_dim=args.ffn_dim, layers=args.layers, fast_h1=args.fast_h1,
        fast_h2=args.fast_h2, policy_hidden=args.policy_hidden, schema=eot.schema,
    ).to(device)
    emb = model.card_emb.weight
    if card_text is not None:
        vectors = card_text["embeddings"]
        matches = [(idx, vectors[card_id]) for card_id, idx in vocab.items() if card_id in vectors]
        if matches:
            indices, rows = zip(*matches)
            indices = list(indices)
            text_dim = card_text["dim"]
            width = min(args.emb_dim, text_dim)
            with torch.no_grad():
                semantic = emb.new_tensor(rows)
                if semantic.shape != (len(indices), text_dim) or text_dim < 1:
                    raise ValueError("Card text embedding vectors must match the declared positive dim.")
                emb[indices, :width] = semantic[:, :width] * 0.5
                if width < args.emb_dim:
                    tail = emb.new_empty((len(indices), args.emb_dim - width))
                    emb[indices, width:] = tail.normal_(std=0.05)
    optimizer = torch.optim.AdamW([
        {"params": [p for p in model.parameters() if p is not emb], "weight_decay": args.wd},
        {"params": [emb], "weight_decay": args.emb_wd},
    ], lr=args.lr)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=args.epochs)
    best_loss, best_state, best_epoch = float("inf"), None, 0

    for epoch in range(1, args.epochs + 1):
        model.train()
        # Shuffle the interleaving while visiting every row of both streams once.
        value_batches = torch.randperm(eot.size).split(args.batch)
        policy_batches = torch.randperm(root.size).split(args.batch)
        batches = [(False, idx) for idx in value_batches] + [(True, idx) for idx in policy_batches]
        for batch_id in torch.randperm(len(batches)).tolist():
            is_policy, idx = batches[batch_id]
            optimizer.zero_grad(set_to_none=True)
            if is_policy:
                pred = model(*root.inputs(idx, device))
                targets = tuple(t[idx].to(device) for t in root.targets)
                batch_outcome = root_outcome[idx].to(device) if root_outcome is not None else None
                loss = policy_loss(pred, root_weights[idx].to(device), targets, args, batch_outcome)
            else:
                pred = model(*eot.inputs(idx, device))
                targets = tuple(t[idx].to(device) for t in eot_targets)
                loss = value_loss(pred, *targets, args)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
        scheduler.step()

        pred = predict(model, val_eot, val_root, args.batch, device)
        metrics = evaluate(pred, val_targets, val_root.targets)
        score = (
            metrics["fast_logloss"] + metrics["deep_logloss"]
            + args.policy_weight * metrics["val_soft_ce"]
            + args.delta_weight * metrics["val_delta_huber"]
        )
        if score < best_loss:
            best_loss, best_epoch = score, epoch
            best_state = {name: t.detach().cpu().clone() for name, t in model.state_dict().items()}
        if epoch == 1 or epoch % 5 == 0 or epoch == args.epochs:
            print(
                f"[seed {seed} epoch {epoch}/{args.epochs}] "
                f"fast LL={metrics['fast_logloss']:.5f} deep LL={metrics['deep_logloss']:.5f} "
                f"policy CE={metrics['val_soft_ce']:.5f}",
                flush=True,
            )

    if best_state is None:
        raise RuntimeError(f"Seed {seed} produced no finite validation checkpoint.")
    model.load_state_dict(best_state)
    return model, best_epoch


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eot-dirs", nargs="+", required=True)
    parser.add_argument("--eot-weights", default="")
    parser.add_argument("--root-dirs", nargs="+", required=True)
    parser.add_argument("--root-weights", default="")
    parser.add_argument("--v62-schema", action="store_true", help="Use V6.2b features (board 14, effect 7, global rules 12)")
    parser.add_argument("--card-text-emb", default="", help="JSON file for semantic card embedding initialization")
    parser.add_argument("--awr-beta", type=float, default=0.0, help="Root policy outcome weighting (0 disables it)")
    parser.add_argument("--td-lambda", type=float, default=0.65)
    parser.add_argument("--teacher", type=str, default="")
    parser.add_argument("--turn0-weight", type=float, default=1.5)
    parser.add_argument("--distill-weight", type=float, default=0.25)
    parser.add_argument("--reply-aux-weight", type=float, default=0.15)
    parser.add_argument("--policy-weight", type=float, default=0.6)
    parser.add_argument("--delta-weight", type=float, default=0.3)
    parser.add_argument("--seeds", type=int, default=3)
    parser.add_argument("--epochs", type=int, default=28)
    parser.add_argument("--batch", type=int, default=256)
    parser.add_argument("--lr", type=float, default=1.2e-3)
    parser.add_argument("--wd", type=float, default=2e-2)
    parser.add_argument("--emb-wd", type=float, default=1e-3)
    parser.add_argument("--board-id-dropout", type=float, default=0.08)
    architecture_dims = {
        "emb-dim": EMB_DIM, "d-model": D_MODEL, "n-heads": N_HEADS, "ffn-dim": FFN_DIM,
        "layers": LAYERS, "fast-h1": FAST_H1, "fast-h2": FAST_H2, "policy-hidden": POLICY_HIDDEN,
    }
    for name, default in architecture_dims.items():
        parser.add_argument(f"--{name}", type=int, default=default)
    parser.add_argument("--out", type=str, required=True)
    args = parser.parse_args()
    for name in architecture_dims:
        if getattr(args, name.replace("-", "_")) < 1:
            parser.error(f"--{name} must be positive")
    if args.d_model % args.n_heads != 0:
        parser.error("--d-model must be divisible by --n-heads")
    for stream in ("eot", "root"):
        weights = getattr(args, stream + "_weights")
        dirs = getattr(args, stream + "_dirs")
        try:
            weights = [float(w) for w in weights.split(",")] if weights else []
        except ValueError:
            parser.error(f"--{stream}-weights must be comma-separated numbers")
        if len(weights) > len(dirs) or any(not np.isfinite(w) or w < 0 for w in weights):
            parser.error(f"--{stream}-weights must be finite nonnegative values, at most one per directory")
        setattr(args, stream + "_weights", weights)
    if min(args.seeds, args.epochs, args.batch) < 1:
        parser.error("--seeds, --epochs and --batch must be positive")
    for name in ("td_lambda", "board_id_dropout"):
        if not 0 <= getattr(args, name) <= 1:
            parser.error(f"--{name.replace('_', '-')} must be between 0 and 1")
    for name in (
        "turn0_weight", "distill_weight", "reply_aux_weight", "policy_weight", "delta_weight", "wd", "emb_wd",
        "awr_beta",
    ):
        value = getattr(args, name)
        if not np.isfinite(value) or value < 0:
            parser.error(f"--{name.replace('_', '-')} must be finite and nonnegative")
    if not np.isfinite(args.lr) or args.lr <= 0:
        parser.error("--lr must be finite and positive")
    return args


def write_json(path, value, *, indent=None):
    path.write_text(json.dumps(value, indent=indent, allow_nan=False) + "\n", encoding="utf-8")


def write_jsonl(path, samples):
    with path.open("w", encoding="utf-8") as f:
        for sample in samples:
            f.write(json.dumps(sample, allow_nan=False) + "\n")


def main():
    args = parse_args()
    schema = V62_SCHEMA if args.v62_schema else V63_SCHEMA
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    card_text = None
    if args.card_text_emb:
        with Path(args.card_text_emb).open(encoding="utf-8-sig") as f:
            card_text = json.load(f)
    eot, outcomes, weights, is_train, trajectories = load_eot(args.eot_dirs, args.eot_weights)
    root_train, root_val = load_root(args.root_dirs, args.root_weights, with_outcomes=args.awr_beta > 0)
    root_train_samples, root_train_weights, *root_train_outcomes = zip(*root_train)
    root_val_samples, *_ = zip(*root_val)

    later = np.asarray([turn >= 1 for _, _, turn in trajectories], dtype=bool)
    train_later = is_train & later
    val_later = ~is_train & later
    if not train_later.any() or not val_later.any():
        raise ValueError("Need Turn >= 1 EOT samples in each seed split.")

    pair_keys = [(s["OwnDeckLabel"], s["OppDeckLabel"]) for s in eot]
    offset = compute_hierarchical_matchup_offsets(eot, outcomes, pair_keys, is_train)
    if args.teacher:
        teacher_prob = predict_teacher_ensemble(args.teacher, eot, offset, device)
        target = compute_td_lambda_targets(outcomes, teacher_prob, trajectories, args.td_lambda)
        print(f"Using TD(lambda={args.td_lambda}) targets", flush=True)
    else:
        target = outcomes
        print("Using terminal outcome targets (--teacher omitted)", flush=True)

    reply = np.clip(np.asarray([float(s.get("ReplyScore", 0.0)) for s in eot]) / 100.0, -6.0, 6.0)
    slope, bias = fit_1d_anchor(reply[train_later], outcomes[train_later])
    anchor = (slope * reply + bias).astype(np.float32)
    reply = reply.astype(np.float32)

    vocab = build_vocab(chain(eot, root_train_samples, root_val_samples), schema=schema)
    raw = dense_features(eot, schema)
    train_raw = raw[is_train]
    mean = train_raw.mean(axis=0)
    std = np.maximum(train_raw.std(axis=0), 1e-3)
    std[GLOBAL_RULES] = np.maximum(std[GLOBAL_RULES], 0.5)
    dense = (raw - mean) / std

    tr_idx = np.flatnonzero(is_train)
    va_idx = np.flatnonzero(~is_train)
    tr_eot = PackedSamples([eot[i] for i in tr_idx], vocab, dense[tr_idx], schema)
    va_eot = PackedSamples([eot[i] for i in va_idx], vocab, dense[va_idx], schema)
    tr_root = PackedPolicy(root_train_samples, vocab, (dense_features(root_train_samples, schema) - mean) / std, schema)
    va_root = PackedPolicy(root_val_samples, vocab, (dense_features(root_val_samples, schema) - mean) / std, schema)
    tr_targets = tuple(torch.from_numpy(t[tr_idx]) for t in (target, weights, offset, later, reply, anchor))
    va_targets = tuple(torch.from_numpy(t[va_idx]) for t in (outcomes, offset, later, reply, anchor))
    root_weights = torch.tensor(root_train_weights, dtype=torch.float32)
    root_outcome = torch.tensor(root_train_outcomes[0], dtype=torch.float32) if root_train_outcomes else None
    print(
        f"device={device} eot={tr_eot.size}/{va_eot.size} root={tr_root.size}/{va_root.size} "
        f"vocab={len(vocab)} anchor_slope={slope:.5f} anchor_bias={bias:.5f}",
        flush=True,
    )

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    verify_eot = np.flatnonzero(later[va_idx])[:100]
    verify_root = root_val_samples[:100]
    write_jsonl(out / "verify-eot.jsonl", (eot[va_idx[i]] for i in verify_eot))
    write_jsonl(out / "verify-root.jsonl", map(verification_sample, verify_root))

    seed_metrics = []
    sum_pred = None
    for seed in range(args.seeds):
        model, best_epoch = train_seed(
            seed, vocab, tr_eot, tr_targets, tr_root, root_weights, va_eot, va_root, va_targets, args, device,
            card_text=card_text, root_outcome=root_outcome,
        )
        pred = predict(model, va_eot, va_root, args.batch, device)
        metrics = {"seed": seed, "epoch": best_epoch, **evaluate(pred, va_targets, va_root.targets)}
        seed_metrics.append(metrics)
        print(f"[seed {seed}] {json.dumps(metrics, allow_nan=False)}", flush=True)
        export_model(model, vocab, mean, std, slope, bias, out / f"unistone-s{seed}.json")

        if sum_pred is None:
            sum_pred = [t.double() for t in pred]
            fast, opp_reply, deep, policy = pred
            write_json(out / "verify-s0-refs.json", {
                "fast": fast[verify_eot].tolist(),
                "oppReply": opp_reply[verify_eot].tolist(),
                "deep": deep[verify_eot].tolist(),
                "policy": [policy[i, :len(s["MctsPolicy"])].tolist() for i, s in enumerate(verify_root)],
            })
        else:
            for total, value in zip(sum_pred, pred):
                total.add_(value)

    ensemble_pred = tuple((t / args.seeds).float() for t in sum_pred)
    ensemble = evaluate(ensemble_pred, va_targets, va_root.targets)
    summary = {
        "eot_train_samples": tr_eot.size,
        "eot_val_samples": va_eot.size,
        "root_train_samples": tr_root.size,
        "root_val_samples": va_root.size,
        "vocab_size": len(vocab),
        "anchor_slope": slope,
        "anchor_bias": bias,
        "seeds": seed_metrics,
        "ensemble": ensemble,
    }
    write_json(out / "train-summary.json", summary, indent=2)
    print(f"[ensemble {args.seeds}] {json.dumps(ensemble, allow_nan=False)}", flush=True)


if __name__ == "__main__":
    main()
