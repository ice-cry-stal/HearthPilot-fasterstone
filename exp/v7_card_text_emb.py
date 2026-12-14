"""Generate offline StonePPO card embeddings from a v7-export-cards catalog."""

import argparse
from collections import Counter
from html import unescape
import json
from pathlib import Path
import re

import numpy as np


DIM = 32
MAX_FEATURES = 2048
TOKEN = re.compile(r"\b\w+\b")
MARKUP = re.compile(r"<[^>]*>|\[x\]|\$", re.IGNORECASE)


def read_catalog(path):
    with Path(path).open(encoding="utf-8-sig") as stream:
        catalog = json.load(stream)
    if isinstance(catalog, dict):
        catalog = catalog.get("Cards", catalog.get("cards", catalog))
    if isinstance(catalog, dict):
        rows = ((card.get("Id") or card_id, card) for card_id, card in catalog.items())
    elif isinstance(catalog, list):
        rows = ((card.get("Id"), card) for card in catalog)
    else:
        raise ValueError("Expected a list or dictionary of catalog cards")
    cards = {}
    for card_id, card in rows:
        card_id = str(card_id or "").strip()
        if not card_id or card_id in cards:
            raise ValueError(f"Missing or duplicate catalog card ID: {card_id!r}")
        cards[card_id] = card
    if not cards:
        raise ValueError("Card catalog is empty")
    return dict(sorted(cards.items()))


def clean_text(value):
    return MARKUP.sub("", unescape(str(value or ""))).casefold()


def terms(document):
    words = TOKEN.findall(document)
    return Counter(words + [f"{a} {b}" for a, b in zip(words, words[1:])])


def normalize(matrix):
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return matrix / np.where(norms > 0, norms, 1.0)


def numpy_tfidf(documents, max_features=MAX_FEATURES):
    counts = list(map(terms, documents))
    frequency, document_frequency = Counter(), Counter()
    for row in counts:
        frequency.update(row)
        document_frequency.update(row.keys())
    selected = sorted(frequency, key=lambda term: (-frequency[term], term))[:max_features]
    vocab = {term: i for i, term in enumerate(sorted(selected))}
    idf = {term: np.log((1 + len(counts)) / (1 + document_frequency[term])) + 1 for term in vocab}
    matrix = np.zeros((len(counts), len(vocab)), dtype=np.float32)
    for i, row in enumerate(counts):
        for term, count in row.items():
            if term in vocab:
                matrix[i, vocab[term]] = count * idf[term]
    return normalize(matrix)


def categories(value):
    if value is None:
        return ()
    if isinstance(value, str):
        value = re.split(r"[,;|]", value)
    elif not isinstance(value, (list, tuple)):
        value = [value]
    return tuple(str(item).strip().casefold() for item in value if str(item).strip())


def structured_features(cards):
    groups = [
        [categories(card.get(key, card.get(alias))) for card in cards]
        for key, alias in (("Type", "CardType"), ("Class", "CardClass"), ("Keywords", "Keywords"))
    ]
    matrices = []
    for group in groups:
        vocab = {value: i for i, value in enumerate(sorted({value for row in group for value in row}))}
        matrix = np.zeros((len(cards), len(vocab)), dtype=np.float32)
        for i, row in enumerate(group):
            for value in row:
                matrix[i, vocab[value]] = 1.0
        matrices.append(matrix)
    stats = np.asarray([
        [float(card.get(key) or 0) for key in ("Cost", "Atk", "Health", "Durability")]
        for card in cards
    ], dtype=np.float32)
    if not np.isfinite(stats).all():
        raise ValueError("Catalog stats must be finite")
    stats /= np.maximum(1.0, np.abs(stats).max(axis=0))
    return np.hstack((*matrices[:2], stats, matrices[2]))


def numpy_projection(matrix, dim=DIM):
    rank = min(dim, *matrix.shape)
    if min(matrix.shape) > dim + 16:
        # Use a fixed randomized range and take the SVD of its small projection.
        rng = np.random.default_rng(42)
        basis = matrix @ rng.standard_normal((matrix.shape[1], rank + 16), dtype=np.float32)
        for _ in range(4):
            q = np.linalg.qr(basis, mode="reduced")[0]
            right = np.linalg.qr(matrix.T @ q, mode="reduced")[0]
            basis = matrix @ right
        q = np.linalg.qr(basis, mode="reduced")[0]
        _, _, right = np.linalg.svd(q.T @ matrix, full_matrices=False)
    else:
        _, _, right = np.linalg.svd(matrix, full_matrices=False)
    right = right[:rank]
    signs = np.sign(right[np.arange(rank), np.abs(right).argmax(axis=1)])
    return matrix @ (right * signs[:, None]).T


def build_embeddings(catalog, dim=DIM, max_features=MAX_FEATURES):
    cards = list(catalog.values())
    documents = [clean_text(card.get("Text")) for card in cards]
    structured = structured_features(cards)
    try:
        from scipy.sparse import csr_matrix, hstack
        from sklearn.decomposition import TruncatedSVD
        from sklearn.feature_extraction.text import TfidfVectorizer
    except ImportError:
        embedding = numpy_projection(np.hstack((numpy_tfidf(documents, max_features), structured)), dim)
    else:
        if any(TOKEN.search(document) for document in documents):
            text = TfidfVectorizer(
                token_pattern=TOKEN.pattern, ngram_range=(1, 2), max_features=max_features,
                lowercase=False, dtype=np.float32,
            ).fit_transform(documents)
            matrix = hstack((text, structured), format="csr")
        else:
            matrix = csr_matrix(structured)
        if min(matrix.shape) > dim:
            embedding = TruncatedSVD(n_components=dim, random_state=42).fit_transform(matrix)
        else:
            embedding = numpy_projection(matrix.toarray(), dim)
    embedding = np.pad(normalize(embedding), ((0, 0), (0, dim - embedding.shape[1])))
    return {"dim": dim, "embeddings": dict(zip(catalog, embedding.tolist()))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", nargs="?", type=Path, default=Path("card_catalog.json"))
    parser.add_argument("--out", type=Path, default=Path("card_text_emb.json"))
    parser.add_argument("--dim", type=int, default=DIM)
    parser.add_argument("--max-features", type=int, default=MAX_FEATURES)
    args = parser.parse_args()
    if min(args.dim, args.max_features) < 1:
        parser.error("--dim and --max-features must be positive")
    result = build_embeddings(read_catalog(args.catalog), args.dim, args.max_features)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, allow_nan=False) + "\n", encoding="utf-8")
    print(f"Wrote {len(result['embeddings'])} x {args.dim} card embeddings to {args.out}")


if __name__ == "__main__":
    main()
