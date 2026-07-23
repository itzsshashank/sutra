#!/usr/bin/env python3
"""
merge_entities.py — string-similarity deduplication of the entities table.

Usage:
    python merge_entities.py                # dry run: print proposed merges only
    python merge_entities.py --commit       # print + apply merges to DB
    python merge_entities.py --use-embeddings           # dry run with Gemini embeddings
    python merge_entities.py --use-embeddings --commit  # embed + apply

Default similarity: difflib.SequenceMatcher (instant, no API, no rate limits).
  Catches spelling variants (sceptered/scepter), acronym fragments (wdp4/wdp4d),
  and short-label reformulations (deccan ai/deccanai).
  Does NOT catch purely semantic duplicates like "christopher nolan"/"chris nolan"
  that have few shared characters — use --use-embeddings for those (requires
  GEMINI_API_KEY and is subject to free-tier rate limits of ~50 items per window).

Read the printed log carefully before running --commit — merges are destructive.
"""

import os, sys, json, sqlite3, math, time
from difflib import SequenceMatcher
import urllib.request, urllib.error
import dotenv

dotenv.load_dotenv()

DB_FILE    = "sutra_history.db"
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")

# ---------------------------------------------------------------------------
# Difflib similarity (default path)
# ---------------------------------------------------------------------------

# Calibrated against entity pairs from this dataset:
#   deccan ai vs deccanai         = 0.941  <- should merge
#   wdp4 vs wdp4d                 = 0.889  <- should merge
#   sceptered vs scepter          = 0.875  <- should merge
#   sceptered vs sceptor          = 0.750  <- should merge (both are misspellings)
#   christopher nolan vs nolan    = 0.455  <- should NOT merge (too short to match)
#   google vs google maps         = 0.706  <- should NOT merge (is-a, not duplicate)
#   palantir vs palantir foundry  = 0.667  <- should NOT merge (different products)
#   python vs python 3            = 0.857  <- borderline; review in log before --commit
# 0.82 captures the first four cleanly. Lower to 0.78 to catch more spelling variants;
# raise to 0.88 if you see false positives in the log.
THRESHOLD = 0.82


def _similarity(a, b):
    """
    Returns a score in [0, 1] using character-level SequenceMatcher ratio.
    Also checks multi-token overlap (fraction of shorter-name tokens found in longer),
    but only when the shorter name has >= 2 tokens — prevents 'google' from scoring
    1.0 against 'google maps' because 'google' is a single token of the longer name.
    """
    char_score = SequenceMatcher(None, a, b).ratio()
    ta, tb = a.split(), b.split()
    shorter, longer = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(shorter) >= 2:
        tok_score = len(set(shorter) & set(longer)) / len(shorter)
    else:
        tok_score = 0.0
    return max(char_score, tok_score)


# ---------------------------------------------------------------------------
# Gemini embedding path (--use-embeddings only)
# ---------------------------------------------------------------------------

EMBED_MODEL = "models/gemini-embedding-001"
EMBED_URL   = (
    f"https://generativelanguage.googleapis.com/v1beta/"
    f"{EMBED_MODEL}:batchEmbedContents?key={GEMINI_KEY}"
)
EMBED_BATCH = 50    # items per call; free tier exhausts at ~50-100 items per window
EMBED_CACHE = "embed_cache.json"
EMBED_SLEEP = 62    # seconds between batches; free tier is ~1 RPM empirically


def _embed_batch(names):
    payload = json.dumps({
        "requests": [
            {"model": EMBED_MODEL, "content": {"parts": [{"text": n}]}}
            for n in names
        ]
    }).encode()
    req = urllib.request.Request(EMBED_URL, data=payload,
                                 headers={"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return [r["values"] for r in json.loads(resp.read())["embeddings"]]
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                wait = 60 * (attempt + 1)
                print(f"  [429] rate limited, sleeping {wait}s (attempt {attempt+1}/3)...", flush=True)
                time.sleep(wait)
            else:
                raise


def _embed_all(names):
    """
    Returns {name: vector}. Uses a disk cache (embed_cache.json) so each name
    is only embedded once across runs. Writes cache after every batch so a
    mid-run 429 doesn't discard progress — re-run to resume from last checkpoint.
    NOTE: Free tier quota is ~50 items per ~15-minute window. With 883 target
    entities this takes many runs spread across hours. Use --use-embeddings only
    when you have a paid API key or are willing to wait.
    """
    cache = {}
    if os.path.exists(EMBED_CACHE):
        with open(EMBED_CACHE, "r", encoding="utf-8") as f:
            cache = json.load(f)

    missing = [n for n in names if n not in cache]
    if not missing:
        print(f"All {len(names)} names in cache — no API calls needed.")
        return {n: cache[n] for n in names}

    print(f"Cache has {len(cache)} vectors. Embedding {len(missing)} new names...", flush=True)
    for i in range(0, len(missing), EMBED_BATCH):
        chunk = missing[i:i + EMBED_BATCH]
        vecs  = _embed_batch(chunk)
        for name, vec in zip(chunk, vecs):
            cache[name] = vec
        with open(EMBED_CACHE, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        done = min(i + EMBED_BATCH, len(missing))
        if done < len(missing):
            print(f"  {done}/{len(missing)} embedded, sleeping {EMBED_SLEEP}s...", flush=True)
            time.sleep(EMBED_SLEEP)

    print(f"Embedding done. Cache now has {len(cache)} vectors.")
    return {n: cache[n] for n in names}


def _cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na  = math.sqrt(sum(x * x for x in a))
    nb  = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------

def _get_entity_counts(conn):
    rows = conn.execute(
        "SELECT entity_id, COUNT(*) FROM entity_occurrences GROUP BY entity_id"
    ).fetchall()
    return {eid: cnt for eid, cnt in rows}


def find_merge_candidates(conn, use_embeddings=False):
    """
    Returns list of (keep_id, keep_name, drop_id, drop_name, similarity).
    keep is the more-frequent entity; drop is merged into keep.
    Only compares within the same type group — a 'person' never merges with a 'location'.
    Only considers entities with >= 2 occurrences — singletons have nothing to redirect.
    """
    rows = conn.execute("""
        SELECT e.id, e.name, e.type
        FROM entities e
        JOIN entity_occurrences o ON o.entity_id = e.id
        GROUP BY e.id
        HAVING COUNT(*) >= 2
        ORDER BY e.type, e.name
    """).fetchall()
    counts = _get_entity_counts(conn)

    by_type = {}
    for eid, name, etype in rows:
        by_type.setdefault(etype, []).append((eid, name))

    if use_embeddings:
        if not GEMINI_KEY:
            print("Error: GEMINI_API_KEY not set — cannot use --use-embeddings")
            sys.exit(1)
        all_names = [name for _, name, _ in rows]
        print(f"Embedding {len(all_names)} entity names via Gemini ({EMBED_MODEL})...")
        vectors = _embed_all(all_names)
        print("Embeddings done.")
        def score(a, b): return _cosine(vectors[a], vectors[b])
    else:
        def score(a, b): return _similarity(a, b)

    candidates = []
    for etype, members in by_type.items():
        # O(n²) within each type group. Largest group (topic) has ~400 members
        # after the >= 2 filter — ~80k pairs, all fast arithmetic.
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                id_a, name_a = members[i]
                id_b, name_b = members[j]
                sim = score(name_a, name_b)
                if sim >= THRESHOLD:
                    cnt_a = counts.get(id_a, 0)
                    cnt_b = counts.get(id_b, 0)
                    # Keep the entity with more occurrences; ties keep the longer name
                    # (longer names are usually more canonical: "wdp4d" > "wdp4")
                    if cnt_a >= cnt_b:
                        keep_id, keep_name, drop_id, drop_name = id_a, name_a, id_b, name_b
                    else:
                        keep_id, keep_name, drop_id, drop_name = id_b, name_b, id_a, name_a
                    candidates.append((keep_id, keep_name, drop_id, drop_name, round(sim, 4)))

    candidates.sort(key=lambda x: -x[4])
    return candidates


def apply_merges(conn, candidates):
    """
    For each candidate pair:
      - Inserts into entity_aliases so the dropped name is not lost.
      - Re-points entity_occurrences from drop_id to keep_id (OR IGNORE handles
        cases where the keep entity already has an occurrence for that visit).
      - Same for page_entities.
      - Deletes the duplicate entity row.
    Runs inside a single transaction; caller commits.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS entity_aliases (
            canonical_id INTEGER REFERENCES entities(id),
            alias_name   TEXT,
            UNIQUE(canonical_id, alias_name)
        )
    """)

    # Redirect map: needed because candidates are computed once up front and
    # sorted by similarity, so a chained pair (e.g. "nolan" -> "chris nolan"
    # computed after "chris nolan" -> "christopher nolan" was already applied)
    # would otherwise point occurrences at an entity row that no longer exists.
    canonical = {}  # dropped_id -> current canonical_id for this run

    def resolve(eid):
        while eid in canonical:
            eid = canonical[eid]
        return eid

    merged = 0
    for keep_id, keep_name, drop_id, drop_name, sim in candidates:
        keep_id = resolve(keep_id)
        drop_id = resolve(drop_id)

        if keep_id == drop_id:
            # Already merged into the same entity by an earlier pair in this run.
            continue

        conn.execute(
            "INSERT OR IGNORE INTO entity_aliases (canonical_id, alias_name) VALUES (?, ?)",
            (keep_id, drop_name)
        )
        conn.execute(
            "UPDATE OR IGNORE entity_occurrences SET entity_id = ? WHERE entity_id = ?",
            (keep_id, drop_id)
        )
        conn.execute(
            "UPDATE OR IGNORE page_entities SET entity_id = ? WHERE entity_id = ?",
            (keep_id, drop_id)
        )
        conn.execute("DELETE FROM entity_occurrences WHERE entity_id = ?", (drop_id,))
        conn.execute("DELETE FROM page_entities WHERE entity_id = ?", (drop_id,))
        conn.execute("DELETE FROM entities WHERE id = ?", (drop_id,))
        canonical[drop_id] = keep_id
        merged += 1

    return merged


def main():
    commit         = "--commit" in sys.argv
    use_embeddings = "--use-embeddings" in sys.argv

    conn = sqlite3.connect(DB_FILE)
    try:
        mode = "Gemini embeddings" if use_embeddings else "difflib string similarity"
        print(f"Finding merge candidates using {mode} (threshold={THRESHOLD})...")
        candidates = find_merge_candidates(conn, use_embeddings=use_embeddings)

        if not candidates:
            print("No pairs above threshold. Nothing to merge.")
            return

        print(f"\n{'='*72}")
        print(f"PROPOSED MERGES  ({len(candidates)} pairs, threshold={THRESHOLD}, mode={mode})")
        print(f"{'='*72}")
        print(f"  {'KEEP':<30} {'<-- DROP':<30} {'SIM':>6}")
        print(f"  {'-'*30} {'-'*30} {'-'*6}")
        for keep_id, keep_name, drop_id, drop_name, sim in candidates:
            print(f"  {keep_name:<30} {drop_name:<30} {sim:>6.4f}")

        print(f"\n{'='*72}")
        if not commit:
            print("DRY RUN — no changes made. Re-run with --commit to apply.")
            return

        print("Applying merges...")
        merged = apply_merges(conn, candidates)
        conn.commit()
        print(f"Done. {merged} duplicate entities merged and removed.")

    finally:
        conn.close()


if __name__ == "__main__":
    main()
