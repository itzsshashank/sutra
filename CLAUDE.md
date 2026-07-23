# CLAUDE.md

Instructions for any AI assistant working in this repository. Follow these
as hard constraints, not suggestions.

## Current Phase: V1 — Browser History Only

This project is in V1. V1 scope is exactly:
- Import Chrome browser history (read the local SQLite `History` file)
- Store it in our own SQLite database
- Full-text search over it (SQLite FTS5)
- A timeline view (sorted by visit time)
- A basic graph of related pages/topics
- 3-5 concrete insights surfaced from the data

Do NOT suggest, scaffold, or start any of the following until explicitly
told the phase has changed:
- A second data source (GitHub, Obsidian, calendar, chat exports, etc.)
- A plugin system, connector interface, or abstract base classes for
  "future data sources"
- A `core/` or `sdk/` or `framework/` directory
- Desktop packaging (Electron, Tauri, PyInstaller, etc.)
- A public API, microservices, or Docker
- A Rust rewrite of any part of the pipeline
- A dedicated graph database (Neo4j, Kuzu, etc.)

If asked to build something in this list, point out it's out of scope for
V1 and ask for confirmation before proceeding.

## Architecture Rule

Do not create abstractions for things that only have one implementation.
Wait until the same pattern appears in at least two working pieces of code
before extracting a shared interface, base class, or config-driven system.
Concretely: do not build a "Connector" abstraction until there are two
real data source importers that already work end to end.

## Tech Stack (V1 — do not deviate without asking)

- Language: Python
- Backend: FastAPI
- Database: SQLite (with FTS5 extension for search)
- Graph: `networkx`, in-process — no external graph database
- Frontend: React (JavaScript, not TypeScript, unless told otherwise)
- Graph visualization: `react-force-graph` or `Cytoscape.js`
- Timeline visualization: `recharts` or plain D3
- LLM calls: used only for structured entity/topic extraction from page
  content, requested with JSON/structured output, not free-form chat
- Embeddings: used only for entity resolution and topic similarity
- No cloud services required to run the app locally
- Serve backend + frontend locally (localhost) — no packaging step yet

## Internal Data Model

Model everything toward these four concepts. Keep the schema loose and
add fields as needed, but don't introduce a fifth top-level concept
without a clear reason:

- **Document** — a raw imported unit (e.g. one visited page)
- **Entity** — a person, place, topic, project, or thing extracted
  from documents
- **Relationship** — a typed, directional link between two entities,
  with a confidence/strength score
- **Event** — a timestamped occurrence (e.g. "visited page X at time T")

Relationships and entities are never deleted, only ranked. Ranking
inputs: recency, frequency, confidence. Low-ranked items are hidden
from the UI by default, not removed from storage.

## Coding Conventions

- Prefer simple, explicit, boring code over clever abstractions.
- Prefer standard library and a small number of well-known dependencies
  over adding new ones. Ask before adding a new dependency.
- Every module should be understandable on its own — avoid deep
  indirection or "magic" configuration-driven behavior at this stage.
- Write code that is easy to delete or rewrite later, not code that
  tries to anticipate future requirements.
- No premature performance optimization. This handles one user's
  personal data locally — correctness and clarity matter more than
  throughput at this stage.

## When Unsure

If a request seems to expand scope beyond current V1, say so explicitly
and ask for confirmation rather than proceeding. Do not silently build
"a little extra" architecture "since we're in there anyway."