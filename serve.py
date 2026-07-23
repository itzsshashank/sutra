#!/usr/bin/env python3
"""
serve.py — local FastAPI server for the Sutra QnA endpoint.

Usage:
    python serve.py

Then open http://localhost:8000/graph.html in your browser.

Endpoints:
    POST /ask   {"question": "..."} -> {"answer": "...", "sessions_used": [...]}
    GET  /       -> serves graph.html
    GET  /*      -> serves any file in the current directory (graph.json, etc.)

Runs on localhost only; no auth needed for single-user local use.
"""

import sys
import pathlib
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

# Import the retrieval + LLM function from the existing pipeline module.
# Both files live in the same directory, so a direct import works.
from read_history import answer_question

HERE = pathlib.Path(__file__).parent

app = FastAPI(title="Sutra", docs_url=None, redoc_url=None)


class AskRequest(BaseModel):
    question: str


@app.post("/ask")
def ask(req: AskRequest):
    """
    Retrieval-based QnA: finds matching entities in the local DB, groups them
    into sessions, and calls the configured LLM (Gemini > OpenAI > Ollama)
    with the session context as the sole source of truth.

    Returns 400 when no matching context is found so the UI can show a
    plain error rather than silently returning an empty answer.
    """
    question = req.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question must not be empty.")
    try:
        result = answer_question(question)
    except ValueError as e:
        # answer_question raises ValueError for all user-visible failure modes
        # (no DB, no entities table, nothing matched, LLM call failed).
        raise HTTPException(status_code=400, detail=str(e))
    return result


# Serve graph.html at the root and all other static assets (graph.json, etc.)
# from the same directory. Mount *after* the /ask route so the API takes priority.
app.mount("/", StaticFiles(directory=str(HERE), html=True), name="static")


if __name__ == "__main__":
    print("Sutra server starting at http://localhost:8000")
    print("Open http://localhost:8000/graph.html in your browser.")
    print("Press Ctrl+C to stop.\n")
    uvicorn.run(
        "serve:app",
        host="127.0.0.1",
        port=8000,
        # reload=False keeps startup fast; no dev-mode watcher needed for local use
        reload=False,
        log_level="warning",  # suppress per-request noise; errors still appear
    )
