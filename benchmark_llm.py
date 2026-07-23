#!/usr/bin/env python3
import urllib.request
import json
import time
import sys

# Standard Ollama local API endpoint
OLLAMA_URL = "http://localhost:11434/api/chat"

# Hardcoded test dataset (10 sample browser history items)
sample_pages = [
    {"index": 0, "title": "GitHub - localstack/localstack: A fully functional local AWS cloud stack", "url": "https://github.com/localstack/localstack"},
    {"index": 1, "title": "Python 3.12 release notes and new features", "url": "https://docs.python.org/3.12/whatsnew/3.12.html"},
    {"index": 2, "title": "React Server Components - official documentation and guides", "url": "https://react.dev/reference/react/use-server"},
    {"index": 3, "title": "Tesla Model Y review 2026: range, pricing, and updates", "url": "https://www.caranddriver.com/tesla/model-y"},
    {"index": 4, "title": "How to deploy a Docker container on AWS ECS Fargate", "url": "https://aws.amazon.com/blogs/containers/deploying-docker-ecs-fargate/"},
    {"index": 5, "title": "Steve Jobs biography, career history, and key milestones", "url": "https://www.biography.com/business-figure/steve-jobs"},
    {"index": 6, "title": "SQLite FTS5 full text search extension guide", "url": "https://www.sqlite.org/fts5.html"},
    {"index": 7, "title": "SpaceX Starship orbital launch flight test 6 results", "url": "https://www.spacex.com/launches/starship-flight-6"},
    {"index": 8, "title": "Rust Programming Language Book - Chapter 4: Ownership", "url": "https://doc.rust-lang.org/book/ch04-01-what-is-ownership.html"},
    {"index": 9, "title": "Introduction to Quantum Computing and Qubits", "url": "https://www.ibm.com/topics/quantum-computing"}
]

# 4 configurations to compare model sizing and CPU vs GPU offloading speeds on T600
configs = [
    {"name": "qwen2.5:3b (GPU default)", "model": "qwen2.5:3b", "num_gpu": -1},
    {"name": "qwen2.5:3b (Forced CPU-only)", "model": "qwen2.5:3b", "num_gpu": 0},
    {"name": "qwen2.5:1.5b (GPU default)", "model": "qwen2.5:1.5b", "num_gpu": -1},
    {"name": "qwen2.5:1.5b (Forced CPU-only)", "model": "qwen2.5:1.5b", "num_gpu": 0}
]

system_prompt = (
    "You are an assistant that extracts entities from web page titles and URLs. "
    "For each page, extract up to 3 short entities (people, projects, topics, or things mentioned) "
    "and a category/type for each. Keep entity names concise (max 3 words). "
    "You MUST return a JSON object matching this schema:\n"
    "{\n"
    "  \"results\": [\n"
    "    {\n"
    "      \"index\": <number>,\n"
    "      \"entities\": [\n"
    "        {\"name\": \"<entity_name>\", \"type\": \"<entity_type>\"}\n"
    "      ]\n"
    "    }\n"
    "  ]\n"
    "}"
)

def run_benchmark():
    print("Ollama Local LLM Inference Benchmark")
    print("=" * 60)
    print("Required Ollama models to pull first:")
    print("  ollama pull qwen2.5:3b")
    print("  ollama pull qwen2.5:1.5b")
    print("=" * 60)
    
    user_content = json.dumps(sample_pages)
    
    for cfg in configs:
        print(f"\nStarting Run: {cfg['name']}...")
        
        payload = {
            "model": cfg["model"],
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            "format": "json",
            "stream": False,
            "options": {
                "num_gpu": cfg["num_gpu"],
                "temperature": 0.0  # Set temperature to 0 to keep benchmarks comparable/deterministic
            }
        }
        
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            OLLAMA_URL,
            data=data,
            headers={"Content-Type": "application/json"}
        )
        
        t0 = time.time()
        try:
            with urllib.request.urlopen(req) as response:
                resp_json = json.loads(response.read().decode("utf-8"))
            t1 = time.time()
        except Exception as e:
            print(f"Error calling local Ollama server for {cfg['model']}: {e}")
            print("Please make sure Ollama is running and the model has been pulled.")
            continue
            
        wall_time = t1 - t0
        content = resp_json.get("message", {}).get("content", "{}")
        
        # Read raw token counts and durations returned in Ollama response metadata
        eval_count = resp_json.get("eval_count", 0)
        eval_duration_ns = resp_json.get("eval_duration", 1) # Avoid division by zero
        tokens_per_sec = eval_count / (eval_duration_ns / 1e9)
        
        print("-" * 50)
        print(f"Wall-clock Duration: {wall_time:.2f} seconds")
        print(f"Tokens Generated:    {eval_count}")
        print(f"Inference Speed:     {tokens_per_sec:.2f} tokens/sec")
        print("-" * 50)
        print("Extraction Result JSON Preview:")
        try:
            print(json.dumps(json.loads(content), indent=2))
        except Exception:
            print(content)
        print("=" * 60)

if __name__ == "__main__":
    run_benchmark()
