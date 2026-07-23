# Sutra: your browser history as a knowledge graph

> **Privacy notice - read before running `--extract-entities`.**
> When using Gemini or OpenAI, entity extraction sends page titles and URLs from your browsing
> history to that cloud API. This data leaves
> your machine and is processed by a third-party cloud service.  
> Please review [Google's Generative AI data usage policy](https://policies.google.com/terms/generative-ai/use-policy)
> before enabling it. Full page content is **never** sent, only titles and URLs.
> Prefer to keep everything local? Use the Ollama backend instead, see
> "Entity extraction" below.

---

## What is this?

Your browser history is a surprisingly honest record of what you actually think about, not what you planned to think about. Sutra ingests that history, makes it searchable, extracts named entities (people, projects, products, topics) using an LLM, and surfaces patterns: what are you researching this month, what topics suddenly spiked this week, which pages cluster together?

It runs entirely on your machine. The only optional cloud call is entity extraction, and the notice above tells you exactly what is sent.

---

## Setup

### Prerequisites

- Python 3.9 or later
- Chrome or Brave browser installed (the history file must exist locally)

### Steps

```bash
# 1. Clone the repository
git clone https://github.com/itzsshashank/sutra.git
cd sutra

# 2. Create and activate a virtual environment
python -m venv .venv

# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Add your API key (only needed if using Gemini or OpenAI for entity extraction)
# Skip this step entirely if you plan to use the local Ollama backend instead
# see the "Entity extraction" section below for setup.
cp .env.example .env
# Open .env and paste your Gemini API key after GEMINI_API_KEY=
# Get a free key at https://aistudio.google.com/apikey
```

---

## Commands

All commands are run from the repository root.

### Sync browser history → local database

```bash
python read_history.py
```

Reads your Chrome/Brave history file, deduplicates entries, and stores them in `sutra_history.db`. Run this first, and re-run it whenever you want to pick up new visits.

### Full-text search

```bash
python read_history.py "your search terms"
```

Fast full-text search over all synced titles and URLs (SQLite FTS5). Returns up to 50 ranked matches.

### Chronological timeline

```bash
python read_history.py --timeline   # or -t
```

Prints the 100 most recent visits as a formatted table.

### Entity extraction *(see privacy notice above)*

```bash
python read_history.py --extract-entities   # or -x
```

Requires one of: a Gemini API key, an OpenAI API key, or a locally running Ollama instance (no key needed). Sends page titles and URLs in batches to the configured LLM backend (Gemini by default, then OpenAI, then local Ollama) and stores extracted entities in the database. Only unprocessed pages are sent on subsequent runs.

Run `python benchmark_llm.py` to compare model size and GPU/CPU speed on your own hardware before choosing a local model.

### Insights

```bash
python read_history.py --insights   # or -i
```

Prints four pre-computed summaries to the terminal:

1. **Top this month vs all-time**: which entities you're reading about right now vs your historical baseline.
2. **New this week**: entities with ≥ 3 mentions in the last 7 days but zero in the preceding week (genuinely new interest).
3. **Trending up**: entities whose mention count is ≥ 3× higher this week vs last week.
4. **Recent sessions**: visit clusters separated by a 30-minute gap, showing which entities co-occurred in each focused browsing burst.

### Terminal relationship graph

```bash
python read_history.py --graph   # or -g
```

Prints up to 15 topic/domain clusters as an ASCII tree; it is separate from the visual `graph.html` dashboard.

### Export graph data

```bash
python read_history.py --export-graph   # or -e
```

Writes a `graph.json` file containing nodes, edges, entities, and insights, the data file consumed by the visual dashboard.

### Visual graph dashboard + Ask your history

```bash
python serve.py
```

Then open [http://localhost:8000/graph.html](http://localhost:8000/graph.html) in your browser.

Run `--export-graph` first to generate `graph.json`. `serve.py` replaces `python -m http.server 8000`, it serves the static files **and** handles the `POST /ask` endpoint for the QnA panel. The plain file server does not support POST and will return a "501 Unsupported method" error if you use it instead.

> **Note on load time:** The interactive graph is rendered entirely in the browser using a force-directed physics simulation. On a large dataset (thousands of nodes), it can take a few seconds for the nodes and edges to settle into position after the page loads. This is normal, the simulation runs until the graph stabilises.

### Entity deduplication

```bash
# Dry run (print proposed merges, make no changes)
python merge_entities.py

# Apply merges
python merge_entities.py --commit

# Use Gemini embeddings for semantic matching (requires GEMINI_API_KEY)
python merge_entities.py --use-embeddings
python merge_entities.py --use-embeddings --commit
```

Finds near-duplicate entity names (e.g. spelling variants, missing spaces, or truncated suffixes ("open ai" / "openai")) using string similarity and merges them. Read the dry-run output carefully before `--commit`, merges are not reversible without a database backup.

---

## Self-references (`_SELF_NAMES` in `read_history.py`)

Because you appear on your own resume, LinkedIn, or portfolio pages, the
entity extractor would otherwise treat your own name as just another entity
you're "interested in." `_SELF_NAMES` flags those so they're excluded from
insights and graph clustering instead of cluttering them.

The default set contains placeholders, replace them with your own name and
any handles/usernames you use, before running `--extract-entities`:

```python
# read_history.py, inside extract_entities_from_db()
_SELF_NAMES = {"yourname", "yourusername"}
```

---

## Known limitations

- **Entity deduplication is approximate.** String-similarity merging (difflib) catches spelling variants but misses purely semantic duplicates like "chris nolan" / "christopher nolan". The `--use-embeddings` flag helps but requires a paid or high-quota API key and is slow on the free tier (~50 items per 15-minute window).

- **Graph rendering is slow on first load** with large datasets. The force-directed layout in `graph.html` runs in-browser JavaScript; a graph.json with thousands of nodes takes several seconds to stabilize. Performance tuning is not a V0 priority.

- **No installer or packaging yet.** There is no `.exe`, no `pip install sutra`, no Docker image. You run the scripts directly from a cloned repo with a Python virtual environment.

- **An LLM backend is required for entity extraction.** The insights and entity graph features only work after running `--extract-entities`, which uses either a Gemini API key, an OpenAI API key, or a locally running Ollama instance. Local Ollama extraction keeps data on your machine, but uses smaller batches and longer timeouts, so large histories can take significantly longer.

- **Chrome/Brave only.** Firefox and Safari use different history file formats and are not supported.

- **Single-user, single-machine.** The database is a local SQLite file. There is no sync, no multi-device support, and no server mode.

---

## License

MIT
