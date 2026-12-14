"""Build AutoStone's semantic vocabulary using an OpenAI-compatible API."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "exp/runs/v82-assets/card_text_emb_256.json"
DEFAULT_BASE_URL = "https://ws-qwswlyjk9g0jzzjy.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "text-embedding-v4"
COST_TYPES = {"MINION", "SPELL", "WEAPON", "LOCATION", "HERO", "HERO_POWER"}
DRY_RUN_SAMPLES = (
    "BE_337e2", "BE_221e", "BE_013", "BE_013t1", "TAG_4327", "TAG_3626", "GLOBAL_CTHUN_PROGRESS",
)
COSINE_PAIRS = (
    ("CS2_029", "CS2_024"),
    ("CS2_029", "CS2_231"),
    ("CS2_024", "CS2_231"),
    ("BE_337e2", "BE_337"),
    ("BE_221e", "BE_221"),
    ("TAG_3626", "EDR_449p"),
    ("GLOBAL_CTHUN_PROGRESS", "BE_013"),
)
EXPLICIT_PROMPTS = {
    "UNKNOWN_SECRET": "Unknown enemy Secret | Secret | Hidden trap triggered by an opponent action.",
    "GLOBAL_CTHUN_PROGRESS": "Global progress counter | C'Thun rituals invoked this game (out of 4 distinct abilities; at 4/4 C'Thun abilities trigger with 4x power).",
    "GLOBAL_NZOTH_DR_POOL": "Global progress counter | Friendly Deathrattle minions summoned/died pool for N'Zoth, Dream's End cost reduction and revival.",
    "GLOBAL_SPELLS_PLAYED": "Global progress counter | Total spells cast by this player this game.",
    "GLOBAL_SPELL_SCHOOLS": "Global progress counter | Distinct spell schools cast by this player this game (Arcane, Fire, Frost, Nature, Holy, Shadow, Fel).",
    "GLOBAL_PENDING_QUEST_REWARD": "Global state | Pending completed Quest reward waiting for hand space.",
    "GLOBAL_HERO_PORTAL": "Global hero effect | Godfrey the Betrayer portal / player-bound persistent hero tag active.",
    "TAG_4327": "Global counter | Herald progress count (upgrades Herald Soldiers and payoffs at 2 and 4 Heralds).",
    "TAG_4534": "Global counter | Herald profile class (determines which class Herald Soldier is summoned).",
    "TAG_3626": "Global counter | Imbue level (upgrades the player's Imbued Hero Power power and scaling).",
    "TAG_2639": "Global counter | Corpses spent this game (unlocks Death Knight Corpse spending payoffs).",
    "TAG_441": "Global counter | Jade Golem size counter (each summoned Jade Golem grows by +1/+1).",
    "TAG_427": "Global counter | Total Mana Crystals Overloaded this game.",
    "TAG_433": "Global effect | Ignore Taunt (friendly characters can bypass enemy Taunt minions).",
    "TAG_4717": "Global hero effect | Godfrey the Betrayer portal state.",
    "TAG_4806": "Global counter | Special progression counter (tag 4806).",
    "TAG_418": "Global counter | Total Mana spent this game.",
    "TAG_394": "Global counter | Number of times Hero Power was used this game.",
    "TAG_417": "Turn counter | Number of friendly minions that attacked this turn.",
    "TAG_398": "Turn counter | Number of friendly minions that died this turn.",
    "TAG_368": "Turn counter | Number of minions killed by this player this turn.",
    "TAG_406": "Turn counter | Number of Hero Power activations this turn.",
    "TAG_821": "Turn counter | Amount of Health restored to Hero this turn.",
    # PayloadRules.CoinReplacement can fall back to a TAG atom in MetaSearchNet.
    "TAG_32318": "Global counter | Card asset ID of the player's current Coin replacement.",
}


class BuildError(Exception):
    pass


def clean_card_text(raw: str) -> str:
    text = re.sub(r"<[^>]+>", "", raw.replace("[x]", ""))
    text = text.replace("\\n", " ").replace("\n", " ").replace("_", " ")
    text = text.replace("$", "").replace("#", "")
    # The catalog attaches a line-break marker to sentence and clause punctuation.
    text = re.sub(r"(?<=[,.:;!?])&", " ", text)
    return " ".join(text.replace("@", " / Upgraded: ").split())


def card_prompt(card, catalog_by_id):
    cid = card["Id"]
    name = clean_card_text(card.get("Name") or "") or cid
    text = clean_card_text(card.get("Text") or "")
    card_type = card["Type"]
    if card_type == "ENCHANTMENT":
        parts = [name, "Enchantment"]
        if text:
            parts.append(f"Effect: {text}")
        stem = re.sub(r"e[0-9a-zA-Z]*$", "", cid)
        if stem != cid:
            for candidate in (stem, re.sub(r"[0-9]+$", "", stem)):
                parent = catalog_by_id.get(candidate)
                if parent is None:
                    continue
                parent_text = clean_card_text(parent.get("Text") or "")
                if parent_text:
                    parent_name = clean_card_text(parent.get("Name") or "") or candidate
                    parts.append(f"Source ({parent_name}): {parent_text}")
                    break
        return " | ".join(parts)

    parts = [name, card_type]
    card_class = card.get("Class")
    if card_class and card_class not in ("INVALID", "NONE"):
        parts.append(card_class)
    if card_type in COST_TYPES:
        parts.append(f"Cost {card.get('Cost', 0)}")
    if card_type == "MINION":
        parts.append(f"{card.get('Atk', 0)}/{card.get('Health', 0)}")
    elif card_type == "WEAPON":
        parts.append(f"{card.get('Atk', 0)}/{card.get('Durability', 0)} weapon")
    elif card_type == "LOCATION":
        parts.append(f"Durability {card.get('Durability', 0)}")
    race = card.get("Race")
    if race and race not in ("INVALID", "NONE"):
        parts.append(f"Tribe: {race}")
    if keywords := card.get("Keywords"):
        parts.append(f"Keywords: {', '.join(keywords)}")
    if text:
        parts.append(text)
    return " | ".join(parts)


def read_csharp(path):
    return re.sub(r"//[^\n]*|/\*.*?\*/", "", path.read_text(encoding="utf-8-sig"), flags=re.S)


def global_prompts(native_cs, fairbot_cs):
    enum = re.search(r"\benum\s+GameTag\b[^{]*\{([^}]*)\}", read_csharp(native_cs))
    if enum is None:
        raise BuildError(f"GameTag enum not found in {native_cs}")
    switch = re.search(
        r"\bbool\s+IsPublicCounterTag\s*\(\s*GameTag\s+(\w+)\s*\)\s*\{"
        r"[^{}]*\bswitch\s*\(\s*\1\s*\)\s*\{([^{}]*)\}",
        read_csharp(fairbot_cs),
    )
    if switch is None:
        raise BuildError(f"IsPublicCounterTag switch not found in {fairbot_cs}")
    excluded_cases = re.fullmatch(
        r"\s*((?:case\s+GameTag\.\w+\s*:\s*)*)return\s+false\s*;"
        r"\s*default\s*:\s*return\s+true\s*;\s*",
        switch[2],
    )
    if excluded_cases is None:
        raise BuildError(f"Unexpected IsPublicCounterTag switch in {fairbot_cs}")
    excluded = set(re.findall(r"case\s+GameTag\.(\w+)", excluded_cases[1]))

    prompts = EXPLICIT_PROMPTS.copy()
    for declaration in enum[1].split(","):
        if not declaration.strip():
            continue
        member = re.fullmatch(r"\s*(\w+)\s*=\s*(-?\d+)\s*", declaration)
        if member is None:
            raise BuildError(f"Unexpected GameTag declaration in {native_cs}: {declaration.strip()}")
        name, value = member[1], int(member[2])
        if 0 < value < 1000 and name not in excluded:
            prompts.setdefault(f"TAG_{value}", f"Global player tag | {name.replace('_', ' ').title()} (GameTag {name}).")
    return prompts


def load_prompts(catalog_path, native_cs, fairbot_cs):
    with catalog_path.open(encoding="utf-8-sig") as source:
        catalog = json.load(source)
    catalog_by_id = {card["Id"]: card for card in catalog}
    if len(catalog_by_id) != len(catalog):
        raise BuildError(f"Duplicate card IDs in {catalog_path}")
    globals_ = global_prompts(native_cs, fairbot_cs)
    if catalog_by_id.keys() & globals_.keys():
        raise BuildError("Card IDs overlap global token IDs")
    prompts = {cid: card_prompt(card, catalog_by_id) for cid, card in catalog_by_id.items()}
    prompts.update(globals_)
    return prompts, len(catalog_by_id)


def checked_vector(value, dimensions):
    if not isinstance(value, list) or len(value) != dimensions:
        raise ValueError(f"Expected an embedding with {dimensions} dimensions")
    if any(type(x) not in (int, float) for x in value):
        raise ValueError("Embedding contains a non-numeric element")
    vector = [float(x) for x in value]
    if not all(map(math.isfinite, vector)):
        raise ValueError("Embedding contains NaN or infinity")
    if math.hypot(*vector) <= 1e-8:
        raise ValueError("Embedding norm is too small to produce a unit vector")
    return vector


def load_cache(path, prompts, dimensions):
    cached = {}
    if not path.exists():
        return cached
    with path.open("rb") as source:
        for line in source:
            try:
                entry = json.loads(line)
                cid = entry["id"]
                if cid in prompts and prompts[cid] == entry["text"]:
                    cached[cid] = checked_vector(entry["embedding"], dimensions)
            except (ValueError, TypeError, KeyError, OverflowError):
                continue
    return cached


def http_error_message(error):
    body = error.read(65536).decode("utf-8", errors="replace")
    try:
        payload = json.loads(body)
        if isinstance(payload, dict):
            message = payload.get("error", payload.get("message"))
            if isinstance(message, dict):
                message = message.get("message")
            if isinstance(message, str):
                return message
    except ValueError:
        pass
    return body.strip() or "empty response body"


def embed_batch(batch, prompts, endpoint, model, dimensions, api_key):
    body = json.dumps({
        "model": model, "input": [prompts[cid] for cid in batch], "dimensions": dimensions,
    }).encode("utf-8")
    request = Request(endpoint, data=body, headers={"Content-Type": "application/json"}, method="POST")
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    retries = 6
    for attempt in range(retries + 1):
        try:
            with urlopen(request, timeout=60) as response:
                payload = json.load(response)
        except HTTPError as error:
            with error:
                if error.code == 400:
                    raise BuildError(f"HTTP 400 for batch starting at {batch[0]}: {http_error_message(error)}") from None
                if error.code not in (429, 500, 502, 503, 504):
                    raise BuildError(f"HTTP {error.code} for batch starting at {batch[0]}") from None
                failure = f"HTTP {error.code}"
        except (URLError, TimeoutError, ConnectionResetError, json.JSONDecodeError, UnicodeDecodeError) as error:
            failure = type(error).__name__
        else:
            try:
                data = payload["data"]
                items = sorted(data, key=lambda item: item["index"])
                indexes = [item["index"] for item in items]
                if any(type(i) is not int for i in indexes) or indexes != list(range(len(batch))):
                    raise ValueError("response indexes do not match the batch")
                return [checked_vector(item["embedding"], dimensions) for item in items]
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                raise BuildError(f"Invalid embedding response for batch starting at {batch[0]}: {error}") from None
        if attempt == retries:
            raise BuildError(f"{failure} for batch starting at {batch[0]} after {retries} retries")
        time.sleep(0.5 * 2**attempt + random.uniform(0, 0.5))


def embed_missing(args, prompts, pending, cached, api_key):
    batches = [pending[i:i + args.batch_size] for i in range(0, len(pending), args.batch_size)]
    endpoint = f"{args.base_url.rstrip('/')}/embeddings"
    args.cache.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    start = time.monotonic()
    done_items = 0
    with args.cache.open("a+b") as cache:
        # Separate any interrupted final record from the first newly appended batch.
        needs_newline = cache.tell() > 0
        if needs_newline:
            cache.seek(-1, os.SEEK_END)
            needs_newline = cache.read(1) != b"\n"

        def run_batch(batch):
            nonlocal needs_newline
            vectors = embed_batch(batch, prompts, endpoint, args.model, args.dimensions, api_key)
            result = dict(zip(batch, vectors))
            records = "".join(
                json.dumps({"id": cid, "text": prompts[cid], "embedding": vector}, ensure_ascii=False) + "\n"
                for cid, vector in result.items()
            )
            with lock:
                if needs_newline:
                    cache.write(b"\n")
                    needs_newline = False
                cache.write(records.encode("utf-8"))
                cache.flush()
            return result

        pool = ThreadPoolExecutor(max_workers=args.concurrency)
        try:
            futures = [pool.submit(run_batch, batch) for batch in batches]
            for done_batches, future in enumerate(as_completed(futures), 1):
                result = future.result()
                cached.update(result)
                done_items += len(result)
                if done_batches % 50 == 0 or done_batches == len(batches):
                    elapsed = max(time.monotonic() - start, 1e-9)
                    rate = done_items / elapsed
                    eta = (len(pending) - done_items) / rate
                    print(f"[{done_batches}/{len(batches)}] {rate:.1f} items/s, elapsed {elapsed:.1f}s, ETA {eta:.1f}s", flush=True)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)


def rounded_unit_vector(vector):
    norm = math.hypot(*vector)
    if not math.isfinite(norm):
        scale = max(map(abs, vector))
        vector = [x / scale for x in vector]
        norm = math.hypot(*vector)
    if norm > 1e-8:
        vector = [x / norm for x in vector]
    return [round(float(x), 6) for x in vector]


def verify_embeddings(embeddings, prompts, dimensions):
    if embeddings.keys() != prompts.keys():
        raise BuildError("Final embeddings do not match the expected token IDs")
    for cid, vector in embeddings.items():
        if len(vector) != dimensions or not all(map(math.isfinite, vector)):
            raise BuildError(f"Invalid final embedding for {cid}")
        norm = math.hypot(*vector)
        if not 0.99 <= norm <= 1.01:
            raise BuildError(f"Final embedding norm out of range for {cid}: {norm}")


def print_cosine_checks(embeddings):
    for left, right in COSINE_PAIRS:
        if left in embeddings and right in embeddings:
            u, v = embeddings[left], embeddings[right]
            cosine = math.fsum(x * y for x, y in zip(u, v)) / (math.hypot(*u) * math.hypot(*v))
            print(f"cosine({left}, {right}) = {cosine:.4f}")


def write_json(path, data, *, indent=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False,
        ) as temp:
            temp_path = Path(temp.name)
            json.dump(
                data, temp, ensure_ascii=False, allow_nan=False, indent=indent,
                separators=(",", ":") if indent is None else None,
            )
            temp.write("\n")
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=ROOT / "exp/runs/v7-assets/card_catalog.json")
    parser.add_argument("--native-cs", type=Path, default=ROOT / "fasterstone/engine/SabberStoneCore/src/Enums/Native.cs")
    parser.add_argument("--fairbot-cs", type=Path, default=ROOT / "fasterstone/plugin/FairBotState.cs")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--cache", type=Path, help="Defaults to emb_cache.jsonl beside --out. Use a separate cache for each model/endpoint.")
    parser.add_argument("--prompts-out", type=Path, default=DEFAULT_OUT.with_name("card_prompts.json"))
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--dimensions", type=int, default=256)
    parser.add_argument("--batch-size", type=int, default=10)
    parser.add_argument("--concurrency", type=int, default=12)
    parser.add_argument("--api-key", help="Overrides BAILIAN_API_KEY, DASHSCOPE_API_KEY, and OPENAI_API_KEY.")
    parser.add_argument("--limit", type=int, default=0, help="Maximum uncached items to embed (0 means all).")
    parser.add_argument("--dry-run", action="store_true", help="Write prompts and print samples without accessing the API.")
    args = parser.parse_args(argv)
    if args.dimensions < 1 or args.batch_size < 1 or args.concurrency < 1 or args.limit < 0:
        parser.error("dimensions, batch size, and concurrency must be positive, and limit must be nonnegative")
    if args.model == DEFAULT_MODEL and args.batch_size > 10:
        parser.error(f"{DEFAULT_MODEL} supports at most 10 inputs per batch")
    if args.cache is None:
        args.cache = args.out.with_name("emb_cache.jsonl")
    return args


def main(argv=None):
    args = parse_args(argv)
    api_key = None
    try:
        inputs = {path.resolve() for path in (args.catalog, args.native_cs, args.fairbot_cs)}
        outputs = {path.resolve() for path in (args.out, args.cache, args.prompts_out)}
        if len(outputs) != 3 or inputs & outputs:
            raise BuildError("Catalog, C# sources, embedding output, cache, and prompt output must not overlap")
        prompts, card_count = load_prompts(args.catalog, args.native_cs, args.fairbot_cs)
        tag_count = sum(cid.startswith("TAG_") for cid in prompts)
        empty = sum(not prompt.strip() for prompt in prompts.values())
        print(f"{len(prompts):,} tokens ({card_count:,} cards, {tag_count:,} tags, "
              f"{len(prompts) - card_count - tag_count:,} special tokens), {empty} empty prompts", flush=True)
        if empty:
            raise BuildError("Vocabulary contains empty prompts")
        write_json(args.prompts_out, dict(sorted(prompts.items())), indent=2)
        if args.dry_run:
            for cid in DRY_RUN_SAMPLES:
                print(f"{cid}: {prompts.get(cid, '(not in this catalog)')}")
            return 0

        cached = load_cache(args.cache, prompts, args.dimensions)
        pending = [cid for cid in prompts if cid not in cached]
        print(f"{len(cached):,} cached, {len(pending):,} uncached", flush=True)
        if pending:
            api_key = args.api_key or os.getenv("BAILIAN_API_KEY") or os.getenv("DASHSCOPE_API_KEY") or os.getenv("OPENAI_API_KEY")
            if not api_key:
                raise BuildError("Uncached items require --api-key, BAILIAN_API_KEY, DASHSCOPE_API_KEY, or OPENAI_API_KEY")
            embed_missing(args, prompts, pending[:args.limit] if args.limit else pending, cached, api_key)

        remaining = len(prompts) - len(cached)
        if remaining:
            print(f"Saved completed batches to {args.cache}. {remaining:,} tokens still need embeddings.")
            return 0

        embeddings = {cid: rounded_unit_vector(cached[cid]) for cid in sorted(prompts)}
        verify_embeddings(embeddings, prompts, args.dimensions)
        write_json(args.out, {
            "model": args.model, "dim": args.dimensions, "count": len(embeddings), "embeddings": embeddings,
        })
        print(f"Wrote {len(embeddings):,} verified embeddings to {args.out}")
        print_cosine_checks(embeddings)
        return 0
    except (BuildError, OSError, ValueError, TypeError, KeyError) as error:
        message = str(error)
        if api_key:
            message = message.replace(api_key, "[REDACTED]")
        print(f"Error: {message}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. Completed batches can be resumed from the cache.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")
    sys.exit(main())
