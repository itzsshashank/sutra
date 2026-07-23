#!/usr/bin/env python3
import os
import sys
import shutil
import tempfile
import sqlite3
import json
import re
import dotenv
from openai import OpenAI
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
import urllib.request

# Ensure UTF-8 output encoding if possible
try:
    sys.stdout.reconfigure(encoding='utf-8')
except AttributeError:
    pass

def safe_print(text="", end="\n"):
    """
    Prints text to stdout, falling back to replacing unencodable characters
    if a UnicodeEncodeError is raised (common on Windows console configurations).
    """
    try:
        print(text, end=end)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or 'utf-8'
        encoded = text.encode(encoding, errors='replace')
        print(encoded.decode(encoding), end=end)

def get_history_paths():
    """
    Scans typical installation paths of Chrome and Brave on Windows, macOS, and Linux,
    and returns a list of dictionaries with browser, profile, and absolute path.
    """
    paths = []
    home = os.path.expanduser("~")
    
    # Define base directories for Chrome and Brave on different operating systems
    if sys.platform.startswith("win32"):
        local_app_data = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        bases = {
            "Chrome": os.path.join(local_app_data, "Google", "Chrome", "User Data"),
            "Brave": os.path.join(local_app_data, "BraveSoftware", "Brave-Browser", "User Data")
        }
    elif sys.platform.startswith("darwin"):
        bases = {
            "Chrome": os.path.join(home, "Library", "Application Support", "Google", "Chrome"),
            "Brave": os.path.join(home, "Library", "Application Support", "BraveSoftware", "Brave-Browser")
        }
    else:  # Linux / Unix
        bases = {
            "Chrome": os.path.join(home, ".config", "google-chrome"),
            "Brave": os.path.join(home, ".config", "BraveSoftware", "Brave-Browser")
        }
        
    for browser, base in bases.items():
        if not os.path.isdir(base):
            continue
            
        # Walk directories inside the base path to find "Default/History" or "Profile */History"
        try:
            for item in os.listdir(base):
                item_path = os.path.join(base, item)
                if os.path.isdir(item_path):
                    if item == "Default" or item.startswith("Profile "):
                        history_file = os.path.join(item_path, "History")
                        if os.path.isfile(history_file):
                            paths.append({
                                "browser": browser,
                                "profile": item,
                                "path": history_file
                            })
        except Exception as e:
            print(f"Warning: Could not list directory {base}: {e}", file=sys.stderr)
            
    # TEMPORARY OVERRIDE: Restrict ingestion to Brave's main profile (Default)
    paths = [p for p in paths if p["browser"] == "Brave" and p["profile"] == "Default"]
    return paths

def chrome_time_to_local_str(chrome_time):
    """
    Converts Chrome's Webkit epoch timestamp (microseconds since 1601-01-01)
    to a human-readable local datetime string.
    """
    if not chrome_time:
        return "N/A"
    try:
        # Seconds since 1601-01-01
        seconds = chrome_time / 1000000.0
        # Initialize as UTC timezone aware to shift to local time cleanly without utcnow()
        utc_dt = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
        local_dt = utc_dt.astimezone()
        return local_dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "N/A"

MONTH_NUMBERS = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}

def parse_question_date_range(question, now=None):
    """Returns the Chrome timestamp range requested by a simple date phrase."""
    now = now or datetime.now().astimezone()
    text = question.lower()
    tz = now.tzinfo
    month_start = lambda year, month: datetime(year, month, 1, tzinfo=tz)

    match = re.search(r"\blast\s+(?:(\d+)\s+)?(days?|weeks?|months?)\b", text)
    if match:
        count = int(match.group(1) or 1)
        unit = match.group(2)
        if unit.startswith("day"):
            start, end = now - timedelta(days=count), now
        elif unit.startswith("week"):
            end = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
            start = end - timedelta(weeks=count)
        else:
            month_index = now.year * 12 + now.month - 1 - count
            start = month_start(month_index // 12, month_index % 12 + 1)
            end = month_start(now.year, now.month)
    elif "this week" in text:
        start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=7)
    elif "this month" in text:
        start = month_start(now.year, now.month)
        month_index = now.year * 12 + now.month
        end = month_start(month_index // 12, month_index % 12 + 1)
    elif "today" in text:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
    elif "yesterday" in text:
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=1)
    else:
        month_names = "|".join(MONTH_NUMBERS)
        match = re.search(rf"\b({month_names})\b(?:\s*,?\s*(\d{{4}}))?", text)
        if match:
            month = MONTH_NUMBERS[match.group(1)]
            year = int(match.group(2) or now.year)
            if not match.group(2) and month > now.month:
                year -= 1
            start = month_start(year, month)
            month_index = year * 12 + month
            end = month_start(month_index // 12, month_index % 12 + 1)
        else:
            match = re.search(r"\b(19\d{2}|20\d{2})\b", text)
            if not match:
                return None
            start = month_start(int(match.group(1)), 1)
            end = month_start(int(match.group(1)) + 1, 1)

    epoch_offset_us = 11644473600 * 1_000_000
    return (
        int(start.timestamp() * 1_000_000 + epoch_offset_us),
        int(end.timestamp() * 1_000_000 + epoch_offset_us),
    )

def read_browser_history(db_path, limit=None):
    """
    Copies the SQLite history file to a temporary location to bypass locking mechanisms,
    queries the last limit entries and the total count, and returns (rows, total_count, error_message).
    """
    temp_dir = tempfile.gettempdir()
    # Unique name in case script is run in parallel
    temp_db_path = os.path.join(temp_dir, f"temp_browser_history_{os.getpid()}")
    
    if os.path.exists(temp_db_path):
        try:
            os.remove(temp_db_path)
        except Exception:
            pass
            
    try:
        shutil.copy2(db_path, temp_db_path)
    except Exception as e:
        return None, 0, f"File copy error (permissions/lock): {e}"
        
    rows = []
    total_count = 0
    conn = None
    error_msg = None
    try:
        conn = sqlite3.connect(temp_db_path)
        cursor = conn.cursor()
        
        # Verify the existence of critical tables
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='urls'")
        if not cursor.fetchone():
            return [], 0, None
            
        # Get total URL entries count from the browser history
        try:
            cursor.execute("SELECT COUNT(*) FROM urls")
            total_count = cursor.fetchone()[0]
        except Exception:
            pass
            
        limit_clause = ""
        if limit is not None:
            limit_val = int(limit)
            limit_clause = f" LIMIT {limit_val}"
            
        # Try joining visits and urls for exact timeline
        try:
            cursor.execute(f"""
                SELECT visits.visit_time, urls.url, urls.title
                FROM visits
                JOIN urls ON visits.url = urls.id
                ORDER BY visits.visit_time DESC
                {limit_clause}
            """)
            for visit_time, url, title in cursor.fetchall():
                rows.append((visit_time, url, title))
        except Exception:
            # Fallback to urls table ordered by last_visit_time
            try:
                cursor.execute(f"""
                    SELECT last_visit_time, url, title
                    FROM urls
                    ORDER BY last_visit_time DESC
                    {limit_clause}
                """)
                for visit_time, url, title in cursor.fetchall():
                    rows.append((visit_time, url, title))
            except Exception as e2:
                error_msg = f"Database query error: {e2}"
                
    except Exception as e:
        error_msg = f"SQLite connection/query error: {e}"
    finally:
        if conn:
            conn.close()
        try:
            os.remove(temp_db_path)
        except Exception:
            pass
            
    if error_msg:
        return None, 0, error_msg
    return rows, total_count, None

# This sync must remain append-only: browser history expires, but prior local visits must be retained.
def store_in_local_db(profile_summaries, db_file="sutra_history.db"):
    """
    Saves the fetched browser history entries to our own SQLite database.
    Prevents duplicates using a UNIQUE constraint on (browser, profile, visit_time, url).
    """
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    
    # Create target table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS visits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            browser TEXT,
            profile TEXT,
            visit_time INTEGER,
            visit_time_local TEXT,
            url TEXT,
            title TEXT,
            UNIQUE(browser, profile, visit_time, url) ON CONFLICT IGNORE
        )
    """)
    visits_before = cursor.execute("SELECT COUNT(*) FROM visits").fetchone()[0]
    
    # Create FTS5 virtual table using external content table 'visits' to save space.
    cursor.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS visits_fts USING fts5(
            title,
            url,
            content='visits',
            content_rowid='id'
        )
    """)
    
    # Triggers to keep FTS5 virtual table index in sync with base visits table.
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS visits_ai AFTER INSERT ON visits BEGIN
            INSERT INTO visits_fts(rowid, title, url) VALUES (new.id, new.title, new.url);
        END
    """)
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS visits_ad AFTER DELETE ON visits BEGIN
            INSERT INTO visits_fts(visits_fts, rowid, title, url) VALUES('delete', old.id, old.title, old.url);
        END
    """)
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS visits_au AFTER UPDATE ON visits BEGIN
            INSERT INTO visits_fts(visits_fts, rowid, title, url) VALUES('delete', old.id, old.title, old.url);
            INSERT INTO visits_fts(rowid, title, url) VALUES (new.id, new.title, new.url);
        END
    """)
    
    total_inserted = 0
    for p in profile_summaries:
        browser = p["browser"]
        profile = p["profile"]
        for visit_time, url, title in p["rows"]:
            time_str = chrome_time_to_local_str(visit_time)
            cursor.execute("""
                INSERT INTO visits (browser, profile, visit_time, visit_time_local, url, title)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (browser, profile, visit_time, time_str, url, title))
            total_inserted += cursor.rowcount
            
    # Rebuild FTS5 index to ensure existing entries from prior runs are fully indexed.
    cursor.execute("INSERT INTO visits_fts(visits_fts) VALUES('rebuild')")
    
    conn.commit()
    visits_after = cursor.execute("SELECT COUNT(*) FROM visits").fetchone()[0]
    safe_print(f"Visits row count: {visits_before} before sync, {visits_after} after sync.")
    if visits_after < visits_before:
        safe_print("WARNING: visits row count decreased during sync; investigate immediately.")
    conn.close()
    return total_inserted

def get_clustered_graph(db_file="sutra_history.db"):
    """
    Reads visits from the local SQLite database and clusters them into topics and domains.
    Returns a list of (topic, domains, total_pages) sorted by total pages descending.
    """
    if not os.path.exists(db_file):
        return []
        
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT title, url FROM visits WHERE title IS NOT NULL AND title != ''")
        rows = cursor.fetchall()
    except Exception as e:
        safe_print(f"Database query error during graph retrieve: {e}")
        rows = []
    finally:
        conn.close()
        
    if not rows:
        return []
        
    # Stop words to filter out common search and platform terms when parsing topics.
    stop_words = {
        "with", "from", "that", "this", "your", "google", "brave", "search",
        "signin", "login", "account", "accounts", "welcome", "interactive",
        "sign", "mail", "gmail", "inbox", "youtube", "watch", "github", "settings"
    }
    
    topic_to_domains = {}
    for title, url in rows:
        parsed = urlparse(url)
        domain = parsed.netloc if parsed.netloc else "unknown"
        if domain.startswith("www."):
            domain = domain[4:]
            
        words = [w.strip(".,;:!?()\"'-").lower() for w in title.split()]
        keywords = [w for w in words if len(w) >= 4 and w not in stop_words and w.isalnum()]
        
        for kw in set(keywords):
            if kw not in topic_to_domains:
                topic_to_domains[kw] = {}
            if domain not in topic_to_domains[kw]:
                topic_to_domains[kw][domain] = []
            # Keep lists short to fit comfortably on screen and inside visual graph.
            if len(topic_to_domains[kw][domain]) < 15:
                topic_to_domains[kw][domain].append((title, url))
                
    top_topics = []
    for topic, domains in topic_to_domains.items():
        total_pages = sum(len(pages) for pages in domains.values())
        if total_pages >= 3:
            top_topics.append((topic, domains, total_pages))
    top_topics.sort(key=lambda x: x[2], reverse=True)
    return top_topics

def export_graph_to_json(db_file="sutra_history.db", output_file="graph.json"):
    """
    Saves the clustered browser history graph data as a JSON file.
    Reuses the get_clustered_graph function.
    """
    top_topics = get_clustered_graph(db_file)
    if not top_topics:
        return False
        
    nodes = {}
    edges = set()
    
    # Process the top 15 topics (matches visual display limits)
    for topic, domains, _ in top_topics[:15]:
        topic_id = f"topic:{topic}"
        nodes[topic_id] = {
            "id": topic_id,
            "label": topic.upper(),
            "type": "topic"
        }
        
        for domain, pages in domains.items():
            domain_id = f"domain:{domain}"
            nodes[domain_id] = {
                "id": domain_id,
                "label": domain,
                "type": "domain"
            }
            
            # Connect topic to base domain
            edges.add((topic_id, domain_id))
            
            for title, url in pages:
                page_id = f"page:{url}"
                nodes[page_id] = {
                    "id": page_id,
                    "label": title,
                    "type": "page",
                    "url": url
                }
                
                # Connect base domain to specific page
                edges.add((domain_id, page_id))
                
    entities_data = []
    try:
        conn = sqlite3.connect(db_file)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT e.name, e.type, COUNT(*) mentions, MAX(v.visit_time) last_seen
            FROM entities e
            JOIN entity_occurrences o ON o.entity_id = e.id
            JOIN visits v ON v.id = o.visit_id
            GROUP BY e.id
            ORDER BY last_seen DESC
        """)
        rows = cursor.fetchall()
        entities_data = [
            {"name": n, "type": t, "mentions": m, "last_seen": ls} for n, t, m, ls in rows
        ]
        conn.close()
    except Exception as e:
        safe_print(f"Error querying entity occurrences during graph export: {e}")

    data = {
        "nodes": list(nodes.values()),
        "edges": [{"from": f, "to": t} for f, t in sorted(edges)],
        "entities": entities_data,
        "insights": _compute_insights(db_file)
    }
    
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return True

# ---------------------------------------------------------------------------
# Insights helpers
# ---------------------------------------------------------------------------

def _compute_insights(db_file="sutra_history.db"):
    """Runs all three insight queries and returns a dict for graph.json."""
    try:
        conn = sqlite3.connect(db_file)
        return {
            "top_this_month": _insight_top_month(conn),
            "new_this_week":  _insight_new_this_week(conn),
            "trending_up":    _insight_trending_up(conn),
            "sessions":       _insight_sessions(conn),
        }
    except Exception as e:
        safe_print(f"Warning: insights query failed: {e}")
        return {}
    finally:
        conn.close()


def _insight_top_month(conn):
    """
    Returns top-10 entities by mention count this calendar month,
    paired with their all-time count — so you can see current vs baseline.
    SQL does all the filtering; Python just reshapes rows.
    """
    # visit_time is Chrome microseconds since 1601-01-01.
    # 11644473600 seconds is the offset from 1601 to Unix epoch;
    # multiply by 1e6 to get microseconds.
    now = datetime.now(timezone.utc)
    month_start_us = int(
        (datetime(now.year, now.month, 1, tzinfo=timezone.utc).timestamp() + 11644473600) * 1_000_000
    )
    rows = conn.execute("""
        SELECT
            e.name,
            e.type,
            COUNT(CASE WHEN v.visit_time >= ? THEN 1 END) AS month_count,
            COUNT(*) AS total_count
        FROM entities e
        JOIN entity_occurrences o ON o.entity_id = e.id
        JOIN visits v ON v.id = o.visit_id
        WHERE e.is_self = 0
        GROUP BY e.id
        HAVING month_count > 0
        ORDER BY month_count DESC
        LIMIT 10
    """, (month_start_us,)).fetchall()
    return [{"name": n, "type": t, "month": mc, "total": tc} for n, t, mc, tc in rows]


def _insight_activity_window(conn):
    """
    Shared helper: returns rows of (name, type, recent_count, prior_count) for
    all entities with >= 1 mention in the last 7 days.
    Separating query from split logic keeps each consumer simple.
    """
    now = datetime.now(timezone.utc)
    epoch_offset_us = 11644473600 * 1_000_000
    recent_start = int((now - timedelta(days=7)).timestamp()  * 1_000_000 + epoch_offset_us)
    prior_start  = int((now - timedelta(days=14)).timestamp() * 1_000_000 + epoch_offset_us)
    return conn.execute("""
        SELECT
            e.name, e.type,
            COUNT(CASE WHEN v.visit_time >= ?                          THEN 1 END) AS recent,
            COUNT(CASE WHEN v.visit_time >= ? AND v.visit_time < ?     THEN 1 END) AS prior
        FROM entities e
        JOIN entity_occurrences o ON o.entity_id = e.id
        JOIN visits v ON v.id = o.visit_id
        WHERE e.is_self = 0
        GROUP BY e.id
        HAVING recent >= 1
        ORDER BY recent DESC
    """, (recent_start, prior_start, recent_start)).fetchall()


def _insight_new_this_week(conn):
    """
    Entities with mentions this week but zero mentions in the preceding week.
    These are genuinely new — not accelerating existing interest.
    Minimum of 3 recent mentions to avoid single-visit noise.
    """
    rows = _insight_activity_window(conn)
    return [
        {"name": n, "type": t, "recent": rc}
        for n, t, rc, pc in rows
        if pc == 0 and rc >= 3
    ][:10]


def _insight_trending_up(conn):
    """
    Entities that existed before this week AND increased >= 3x vs the prior week.
    Prior > 0 is the key guard — this separates 'accelerating' from 'brand new'.
    Ratio cutoff of 3x: going from 2 -> 6 is noteworthy; 1 -> 2 is not.
    """
    rows = _insight_activity_window(conn)
    trending = [
        {"name": n, "type": t, "recent": rc, "prior": pc,
         "ratio": round(rc / pc, 1)}
        for n, t, rc, pc in rows
        if pc > 0 and rc / pc >= 3
    ]
    trending.sort(key=lambda r: -r["ratio"])
    return trending[:10]


def _insight_sessions(conn):
    """
    Groups visits into 'sessions': a session boundary is a gap of > 30 minutes
    between consecutive visits. 30 min is a standard UX heuristic for session
    timeout (same as Google Analytics uses) — short enough to catch focused bursts,
    long enough to not split a single browsing flow into fragments.
    Returns the 10 most recent sessions with their distinct entity sets.
    """
    # Pull visit_time + entities in one shot; session grouping happens in Python
    # because SQLite lacks window functions in older builds and the gap logic
    # is clearer in one short loop than a recursive CTE.
    rows = conn.execute("""
        SELECT v.visit_time, e.name, e.type
        FROM visits v
        JOIN entity_occurrences o ON o.visit_id = v.id
        JOIN entities e ON e.id = o.entity_id
        WHERE e.is_self = 0
        ORDER BY v.visit_time
    """).fetchall()

    if not rows:
        return []

    sessions, cur_entities, cur_start, prev_time = [], set(), rows[0][0], rows[0][0]
    GAP_US = 30 * 60 * 1_000_000  # 30 minutes in Chrome microseconds
    for vt, name, _ in rows:
        if vt - prev_time > GAP_US:
            if cur_entities:
                sessions.append({"start_us": cur_start, "entities": sorted(cur_entities)})
            cur_entities, cur_start = set(), vt
        cur_entities.add(name)
        prev_time = vt
    if cur_entities:
        sessions.append({"start_us": cur_start, "entities": sorted(cur_entities)})

    # Convert Chrome us to a readable local string for the UI
    CHROME_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)
    def fmt(us):
        return (CHROME_EPOCH + timedelta(microseconds=us)).astimezone().strftime("%Y-%m-%d %H:%M")

    # Most recent 10 sessions that have at least 2 distinct entities (single-entity
    # sessions are just a lone page visit, not an interesting research burst)
    result = [
        {"start": fmt(s["start_us"]), "entities": s["entities"]}
        for s in reversed(sessions)
        if len(s["entities"]) >= 2
    ][:10]
    return result


def show_insights(db_file="sutra_history.db"):
    """Prints all three insights to the terminal."""
    ins = _compute_insights(db_file)

    safe_print("=" * 60)
    safe_print("INSIGHT 1 — TOP ENTITIES THIS MONTH vs ALL-TIME")
    safe_print("=" * 60)
    for r in ins.get("top_this_month", []):
        safe_print(f"  {r['name']:<30} {r['type']:<14} this month: {r['month']:>4}   all-time: {r['total']:>4}")

    safe_print()
    safe_print("=" * 60)
    safe_print("INSIGHT 2a — NEW THIS WEEK (no mentions prior 7d, >= 3 this week)")
    safe_print("=" * 60)
    for r in ins.get("new_this_week", []):
        safe_print(f"  {r['name']:<30} {r['type']:<14} {r['recent']:>3} mentions")
    if not ins.get("new_this_week"):
        safe_print("  (no new entities with >= 3 mentions this week)")

    safe_print()
    safe_print("=" * 60)
    safe_print("INSIGHT 2b — TRENDING UP (prior > 0, ratio >= 3x vs last 7d)")
    safe_print("=" * 60)
    for r in ins.get("trending_up", []):
        safe_print(f"  {r['name']:<30} {r['type']:<14} recent: {r['recent']:>3}   prior: {r['prior']:>3}   ratio: {r['ratio']}x")
    if not ins.get("trending_up"):
        safe_print("  (no entities trending up >= 3x this week)")

    safe_print()
    safe_print("=" * 60)
    safe_print("INSIGHT 3 — RECENT SESSIONS (30-min gap boundary, >= 2 entities)")
    safe_print("=" * 60)
    for s in ins.get("sessions", []):
        safe_print(f"  [{s['start']}]  {', '.join(s['entities'])}")


def extract_entities_from_db(db_file="sutra_history.db"):
    """
    Reads distinct (title, url) pairs from the visits table that have not yet had
    entities extracted, batches them, calls the best available LLM backend (Gemini API,
    OpenAI API, or local Ollama) to extract entities, and stores them in the entities
    and page_entities tables.
    """
    dotenv.load_dotenv()
    gemini_key = os.environ.get("GEMINI_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")
    
    # Select LLM backend
    if gemini_key:
        backend_info = "Gemini API (gemini-3.1-flash-lite)"
    elif openai_key:
        backend_info = "OpenAI API (gpt-4.1-mini)"
    else:
        backend_info = "Ollama (local fallback, qwen2.5:3b)"
    safe_print(f"Starting LLM entity extraction pipeline using {backend_info}...")
    
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    
    # Initialize target tables
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE,
            type TEXT,
            is_self INTEGER DEFAULT 0
        )
    """)
    # Add migration to introduce is_self column on existing DB instances
    try:
        cursor.execute("ALTER TABLE entities ADD COLUMN is_self INTEGER DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass # Column already exists
        
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS page_entities (
            page_url TEXT,
            entity_id INTEGER,
            UNIQUE(page_url, entity_id) ON CONFLICT IGNORE
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS entity_occurrences (
            entity_id INTEGER REFERENCES entities(id),
            visit_id  INTEGER REFERENCES visits(id),
            UNIQUE(entity_id, visit_id)
        )
    """)
    conn.commit()
    
    # Query distinct titles and URLs along with their latest visit ID.
    try:
        cursor.execute("""
            SELECT title, url, MAX(id) AS visit_id
            FROM visits 
            WHERE title IS NOT NULL AND title != '' 
              AND url NOT IN (SELECT DISTINCT page_url FROM page_entities)
            GROUP BY url, title
        """)
        pages = cursor.fetchall()
    except Exception as e:
        safe_print(f"Error reading database: {e}")
        conn.close()
        return
        
    if not pages:
        safe_print("No new distinct page entries found to process.")
        conn.close()
        return
        
    system_prompt = """
    You are an assistant that extracts entities from web page titles and URLs.
    You will be given a JSON array of pages, each with "index", "title", and "url".
    For each page, extract up to 3 short entities (people, projects, topics, or things mentioned) and a category/type for each.
    Keep entity names concise (short labels, max 3 words, lowercase normalized).
    
    You MUST choose the entity "type" from this list of allowed types ONLY:
    allowed types: person, organization, location, topic, product, document, event, game, book, platform

    You MUST return a JSON object with a single key "results" containing an array of page extractions:
    {
      "results": [
        {
          "index": <index>,
          "entities": [
            {"name": "<entity_name>", "type": "<entity_type>"}
          ]
        }
      ]
    }
    """
    
    pages_processed = 0
    entities_extracted = 0
    batches_failed = 0

    # Local CPU inference throughput is lower than hosted cloud APIs, so we use
    # a smaller batch size (10 vs 50) and a longer HTTP timeout (300s vs 90s)
    # for Ollama to prevent timeout failures and RAM thrashing during generation.
    if gemini_key or openai_key:
        batch_size = 50
    else:
        batch_size = 10

        # Perform a throwaway warmup request to load Ollama weights from disk into memory
        # before starting real work so cold-start loading time doesn't consume batch timeouts.
        try:
            warmup_req = urllib.request.Request(
                "http://localhost:11434/api/chat",
                data=json.dumps({
                    "model": "qwen2.5:3b",
                    "messages": [{"role": "user", "content": "warmup"}],
                    "stream": False
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(warmup_req, timeout=120):
                pass
        except Exception:
            pass
    
    for start_idx in range(0, len(pages), batch_size):
        batch = pages[start_idx : start_idx + batch_size]
        user_content = json.dumps([{"index": i, "title": t, "url": u} for i, (t, u, _) in enumerate(batch)])
        
        # Rate limit delay for Gemini API free tier (max 15 requests per minute)
        if gemini_key and start_idx > 0:
            time.sleep(4.2)
            
        attempts = 2
        for attempt in range(attempts):
            try:
                content = None
                
                # 1. Gemini API (REST HTTP request)
                if gemini_key:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent?key={gemini_key}"
                    payload = {
                        "contents": [{
                            "parts": [{
                                "text": f"{system_prompt}\n\nHere is the input pages JSON:\n{user_content}"
                            }]
                        }],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "temperature": 0.1
                        }
                    }
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"}
                    )
                    with urllib.request.urlopen(req, timeout=90) as response:
                        res_json = json.loads(response.read().decode("utf-8"))
                    
                    try:
                        content = res_json["candidates"][0]["content"]["parts"][0]["text"]
                    except (KeyError, IndexError) as err:
                        raise ValueError(f"Gemini API returned unexpected JSON structure: {err}. Response: {res_json}")
                
                # 2. OpenAI API (REST HTTP request fallback)
                elif openai_key:
                    url = "https://api.openai.com/v1/chat/completions"
                    payload = {
                        "model": "gpt-4.1-mini",
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_content}
                        ],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.1
                    }
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(payload).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {openai_key}"
                        }
                    )
                    with urllib.request.urlopen(req, timeout=90) as response:
                        res_json = json.loads(response.read().decode("utf-8"))
                    content = res_json["choices"][0]["message"]["content"]
                    
                # 3. Ollama local API fallback
                else:
                    url = "http://localhost:11434/api/chat"
                    # Constrain Ollama sampling directly using a formal JSON Schema dictionary in the format parameter
                    ollama_schema = {
                        "type": "object",
                        "properties": {
                            "results": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "index": {"type": "integer"},
                                        "entities": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "name": {"type": "string"},
                                                    "type": {"type": "string"}
                                                },
                                                "required": ["name", "type"]
                                            }
                                        }
                                    },
                                    "required": ["index", "entities"]
                                }
                            }
                        },
                        "required": ["results"]
                    }
                    payload = {
                        "model": "qwen2.5:3b",
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_content}
                        ],
                        "format": ollama_schema,
                        "stream": False,
                        "options": {
                            "temperature": 0.1
                        }
                    }
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"}
                    )
                    # 300s timeout for local CPU inference (vs 90s cloud API default)
                    with urllib.request.urlopen(req, timeout=300) as response:
                        res_json = json.loads(response.read().decode("utf-8"))
                    content = res_json["message"]["content"]
                    
                if not content:
                    raise ValueError("No text content returned from the LLM backend")
                    
                # Break the retry loop if successful
                break
                
            except Exception as req_err:
                if attempt == attempts - 1:
                    raise req_err
                if "429" in str(req_err):
                    safe_print(f"Rate limit hit on batch {start_idx // batch_size + 1}. Retrying in 12s...")
                    time.sleep(12)
                else:
                    time.sleep(2)
                    
        try:
            res_data = json.loads(content)
            
            # Validate response shape matches expected structure
            if not isinstance(res_data, dict) or "results" not in res_data:
                raise ValueError("Missing 'results' key in JSON response")
                
            batch_results = res_data["results"]
            if not isinstance(batch_results, list):
                raise ValueError("'results' must be a list in JSON response")
                
            for item in batch_results:
                if not isinstance(item, dict) or "index" not in item or "entities" not in item:
                    raise ValueError("Item missing index or entities array")
                idx = item["index"]
                if not isinstance(idx, int) or idx < 0 or idx >= len(batch):
                    raise ValueError(f"Result index {idx} is out of bounds for batch size {len(batch)}")
                for ent in item["entities"]:
                    if "name" not in ent or "type" not in ent:
                        raise ValueError("Entity object missing name or type")
                        
            # Store validated results in a transaction
            for item in batch_results:
                idx = item["index"]
                url = batch[idx][1]
                visit_id = batch[idx][2]
                
                for ent in item["entities"]:
                    # Normalize: lowercase, strip whitespace, strip trailing punctuation (e.g. trailing dots, commas, etc.)
                    name = ent["name"].strip().strip(".,;:!?()\"'-").lower()
                    ent_type = ent["type"].strip().lower()
                    if not name:
                        continue
                    
                    # Task 1: Constrain type vocabulary
                    allowed_types = {"person", "organization", "location", "topic", "product", "document", "event", "game", "book", "platform"}
                    if ent_type not in allowed_types:
                        safe_print(f"Warning: Entity '{name}' returned invalid type '{ent_type}'. Remapping to 'topic'.")
                        ent_type = "topic"
                        
                    # Flag self entities: check against all known surface forms of the owner's name.
                    # This is a set match rather than a single string so new aliases (e.g. usernames)
                    # can be added here without restructuring the logic.
                    is_self = 0
                    # Replace these with your own name(s) and username(s).
                    # Entities matching any entry here are flagged is_self=1 and
                    # excluded from insights and graph clustering.
                    _SELF_NAMES = {"yourname", "yourusername"}
                    if ent_type == "person":
                        cleaned_name = "".join(c for c in name if c.isalnum())
                        if cleaned_name in _SELF_NAMES:
                            is_self = 1
                            
                    try:
                        # Task 2: Check if normalized name already exists to reuse ID (exact-match dedup)
                        cursor.execute("SELECT id FROM entities WHERE name = ?", (name,))
                        row = cursor.fetchone()
                        if row:
                            entity_id = row[0]
                        else:
                            cursor.execute("INSERT OR IGNORE INTO entities (name, type, is_self) VALUES (?, ?, ?)", (name, ent_type, is_self))
                            cursor.execute("SELECT id FROM entities WHERE name = ?", (name,))
                            entity_id = cursor.fetchone()[0]
                        
                        cursor.execute("INSERT OR IGNORE INTO page_entities (page_url, entity_id) VALUES (?, ?)", (url, entity_id))
                        cursor.execute("INSERT OR IGNORE INTO entity_occurrences (entity_id, visit_id) VALUES (?, ?)", (entity_id, visit_id))
                        entities_extracted += 1
                    except Exception as e:
                        safe_print(f"Database insertion warning: {e}")
                        
            conn.commit()
            pages_processed += len(batch)
            
        except Exception as err:
            batches_failed += 1
            safe_print(f"Warning: Batch {start_idx // batch_size + 1} failed validation/API call. Error: {err}")
            
    conn.close()
    
    safe_print("=" * 60)
    safe_print("LLM ENTITY EXTRACTION RUN SUMMARY:")
    safe_print("=" * 60)
    safe_print(f"Unique pages processed successfully: {pages_processed}")
    safe_print(f"New entity links extracted:          {entities_extracted}")
    safe_print(f"Batches failed validation:           {batches_failed}")
    safe_print("=" * 60 + "\n")

def answer_question(question, db_file="sutra_history.db"):
    """
    Retrieval-based QnA over the local entity/session data.

    Steps:
      1. Tokenise the question and find entities in the DB whose names contain
         any token (case-insensitive substring match — fast, no embeddings).
      2. Pull the browsing sessions those entities appeared in (same 30-min gap
         logic as _insight_sessions, but filtered to the matched entities).
      3. Build a plain-text context block and call the configured LLM backend
         with a strict "answer only from the provided context" system prompt.

    Returns {"answer": str, "sessions_used": list[dict]}.
    Raises ValueError with a user-visible message if the question yields no
    matching context — caller should surface this instead of calling the LLM.
    """
    dotenv.load_dotenv()
    gemini_key = os.environ.get("GEMINI_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")

    if not os.path.exists(db_file):
        raise ValueError(f"Database not found: {db_file}. Run sync first.")

    # Date detection must happen before the entity fallback: a date-only question
    # still needs to query that period, rather than silently using recent sessions.
    date_range = parse_question_date_range(question)

    # --- Step 1: token-based entity retrieval ---
    # Split on whitespace + punctuation, keep tokens >= 3 chars to avoid
    # matching "a", "my", "the" against entity names.
    tokens = [t.strip(".,?!\"'").lower() for t in question.split() if len(t.strip(".,?!\"'")) >= 3]
    if not tokens and not date_range:
        raise ValueError("Question too short to retrieve anything meaningful.")

    conn = sqlite3.connect(db_file)
    try:
        # Check entities table exists (DB may not have had extract-entities run yet)
        has_entities = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entities'"
        ).fetchone()
        has_occurrences = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_occurrences'"
        ).fetchone()
        if not (has_entities and has_occurrences) and not date_range:
            raise ValueError(
                "No entity data found. Run --extract-entities first, then ask again."
            )
        entity_source = "entities e" if has_entities else "(SELECT NULL id, NULL name, NULL type, 0 is_self WHERE 0) e"
        entity_joins = (
            "LEFT JOIN entity_occurrences o ON o.visit_id = v.id "
            "LEFT JOIN entities e ON e.id = o.entity_id AND e.is_self = 0"
            if has_entities and has_occurrences else
            "LEFT JOIN (SELECT NULL visit_id, NULL entity_id WHERE 0) o ON 1 = 0 "
            "LEFT JOIN (SELECT NULL id, NULL name, NULL type, 0 is_self WHERE 0) e ON 1 = 0"
        )

        # Build OR clause: entity name must contain at least one question token.
        like_clauses = " OR ".join(["LOWER(e.name) LIKE ?" for _ in tokens])
        like_params  = [f"%{t}%" for t in tokens]

        matched_entities = conn.execute(
            f"""
            SELECT DISTINCT e.id, e.name, e.type
            FROM {entity_source}
            WHERE e.is_self = 0 AND ({like_clauses})
            ORDER BY e.name
            """,
            like_params,
        ).fetchall()

        if not matched_entities and not date_range:
            raise ValueError(
                f"Nothing found in your history matching '{question}'. "
                "Try a different keyword — entity names must be in the database "
                "(run --extract-entities if you haven't yet)."
            )

        matched_ids = [row[0] for row in matched_entities]

        # --- Step 2: pull sessions that contain any matched entity ---
        # Same 30-min gap grouping as _insight_sessions.
        id_placeholders = ",".join("?" * len(matched_ids))
        visit_filter = "v.visit_time >= ? AND v.visit_time < ?" if date_range else f"o.entity_id IN ({id_placeholders}) AND e.is_self = 0"
        visit_params = date_range if date_range else matched_ids
        visit_rows = conn.execute(
            f"""
            SELECT v.visit_time, v.visit_time_local, v.title, v.url,
                   e.name, e.type
            FROM visits v
            {entity_joins}
            WHERE {visit_filter}
            ORDER BY v.visit_time
            """,
            visit_params,
        ).fetchall()
    finally:
        conn.close()

    if not visit_rows:
        if date_range:
            raise ValueError(f"No visits found in the requested date range for '{question}'.")
        raise ValueError(
            f"Matched entities exist but no visit sessions were found for '{question}'."
        )

    # Group into sessions (30-min gap, same heuristic as insights)
    GAP_US = 30 * 60 * 1_000_000
    sessions = []
    cur_session = []
    prev_time = visit_rows[0][0]

    for vt, vt_local, title, url, ent_name, ent_type in visit_rows:
        if vt - prev_time > GAP_US and cur_session:
            sessions.append(cur_session)
            cur_session = []
        cur_session.append((vt_local, title, url, ent_name, ent_type))
        prev_time = vt
    if cur_session:
        sessions.append(cur_session)

    # Keep the 10 most recent sessions to stay within LLM context limits
    sessions = sessions[-10:]

    # --- Step 3: build context and call LLM ---
    context_lines = []
    sessions_used = []
    for sess in sessions:
        start_time = sess[0][0]  # visit_time_local of first entry
        entities_in_session = sorted({row[3] for row in sess if row[3]})
        pages_in_session = [(row[1], row[2]) for row in sess if row[1]]
        # Deduplicate pages preserving order
        seen_urls = set()
        unique_pages = []
        for title, url in pages_in_session:
            if url not in seen_urls:
                seen_urls.add(url)
                unique_pages.append((title, url))

        context_lines.append(f"Session [{start_time}]")
        context_lines.append(f"  Entities: {', '.join(entities_in_session)}")
        for title, url in unique_pages[:8]:  # cap per-session page list
            context_lines.append(f"  Page: {title} ({url})")
        context_lines.append("")

        sessions_used.append({
            "start": start_time,
            "entities": entities_in_session,
            "pages": [{"title": t, "url": u} for t, u in unique_pages[:8]],
        })

    context_text = "\n".join(context_lines).strip()

    system_prompt = (
        "You are a personal knowledge assistant. "
        "Answer the user's question using ONLY the browsing session data provided below. "
        "Do not add facts, inferences, or knowledge from outside this data. "
        "If the data does not contain enough information to answer, say so plainly.\n\n"
        "=== BROWSING CONTEXT ===\n"
        f"{context_text}\n"
        "========================"
    )

    try:
        if gemini_key:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/"
                f"models/gemini-3.1-flash-lite:generateContent?key={gemini_key}"
            )
            payload = {
                "contents": [{"parts": [{"text": f"{system_prompt}\n\nQuestion: {question}"}]}],
                "generationConfig": {"temperature": 0.2},
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                res = json.loads(resp.read())
            answer = res["candidates"][0]["content"]["parts"][0]["text"].strip()

        elif openai_key:
            url = "https://api.openai.com/v1/chat/completions"
            payload = {
                "model": "gpt-4.1-mini",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question},
                ],
                "temperature": 0.2,
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {openai_key}",
                },
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                res = json.loads(resp.read())
            answer = res["choices"][0]["message"]["content"].strip()

        else:
            # Local Ollama fallback — no API key required
            url = "http://localhost:11434/api/chat"
            payload = {
                "model": "qwen2.5:3b",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question},
                ],
                "stream": False,
                "options": {"temperature": 0.2},
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                res = json.loads(resp.read())
            answer = res["message"]["content"].strip()

    except Exception as e:
        raise ValueError(f"LLM call failed: {e}")

    return {"answer": answer, "sessions_used": sessions_used}


def main():
    # Check if a command line search query or timeline/graph flag is provided.
    if len(sys.argv) > 1:
        arg = sys.argv[1].lower()
        if arg in ("--timeline", "-t"):
            db_file = "sutra_history.db"
            if not os.path.exists(db_file):
                safe_print(f"Error: Local database {db_file} does not exist. Run sync first.")
                return
                
            conn = sqlite3.connect(db_file)
            cursor = conn.cursor()
            try:
                # Query the latest 100 entries from the visits table, sorted by raw visit time.
                cursor.execute("""
                    SELECT visit_time_local, browser, profile, title, url
                    FROM visits
                    ORDER BY visit_time DESC
                    LIMIT 100
                """)
                results = cursor.fetchall()
            except Exception as e:
                safe_print(f"Database query error during timeline retrieve: {e}")
                results = []
            finally:
                conn.close()
                
            if not results:
                safe_print("No browser history records found in local database.")
                return
                
            safe_print("=" * 120)
            safe_print("CHRONOLOGICAL BROWSER HISTORY TIMELINE (limit 100)")
            safe_print("=" * 120)
            safe_print(f"{'Date & Time':<20} | {'Browser (Profile)':<20} | {'Title':<40} | {'URL'}")
            safe_print("-" * 120)
            
            for time_str, browser, profile, title, url in results:
                title_str = title if title else ""
                if len(title_str) > 40:
                    title_str = title_str[:37] + "..."
                browser_info = f"{browser} ({profile})"
                if len(browser_info) > 20:
                    browser_info = browser_info[:17] + "..."
                safe_print(f"{time_str:<20} | {browser_info:<20} | {title_str:<40} | {url}")
            safe_print("=" * 120 + "\n")
            return
            
        if arg in ("--graph", "-g"):
            db_file = "sutra_history.db"
            top_topics = get_clustered_graph(db_file)
            if not top_topics:
                safe_print("No clusters of related pages/topics found.")
                return
                
            safe_print("=" * 120)
            safe_print("RELATIONSHIP GRAPH OF RELATED TOPICS & DOMAINS (Hierarchical Bipartite ASCII)")
            safe_print("=" * 120 + "\n")
            
            # Render ASCII tree network graph representing relationships.
            for topic, domains, count in top_topics[:15]:  # Limit to top 15 topics.
                safe_print(f"* Topic: [{topic.upper()}] ({count} pages connected)")
                
                domain_items = list(domains.items())
                for d_idx, (domain, pages) in enumerate(domain_items):
                    is_last_domain = d_idx == len(domain_items) - 1
                    d_prefix = "└── " if is_last_domain else "├── "
                    d_child_prefix = "    " if is_last_domain else "│   "
                    
                    safe_print(f"{d_prefix}Domain: {domain} ({len(pages)} pages)")
                    
                    for p_idx, (title, url) in enumerate(pages):
                        is_last_page = p_idx == len(pages) - 1
                        p_prefix = "└── " if is_last_page else "├── "
                        
                        # Truncate titles to look clean in terminal.
                        title_str = title
                        if len(title_str) > 50:
                            title_str = title_str[:47] + "..."
                        safe_print(f"{d_child_prefix}{p_prefix}{title_str} ({url})")
                safe_print()
            return
            
        if arg in ("--export-graph", "-e"):
            db_file = "sutra_history.db"
            output_file = "graph.json"
            if export_graph_to_json(db_file, output_file):
                safe_print(f"Graph data successfully exported to {output_file}")
            else:
                safe_print("Error: Could not export graph. Ensure database exists and is synced.")
            return
            
        if arg in ("--extract-entities", "-x"):
            db_file = "sutra_history.db"
            if not os.path.exists(db_file):
                safe_print(f"Error: Local database {db_file} does not exist. Run sync first.")
                return
            extract_entities_from_db(db_file)
            return

        if arg in ("--insights", "-i"):
            db_file = "sutra_history.db"
            if not os.path.exists(db_file):
                safe_print(f"Error: Local database {db_file} does not exist. Run sync first.")
                return
            show_insights(db_file)
            return
            
        # Fall back to matching entries via SQLite FTS5 full-text search.
        query = " ".join(sys.argv[1:])
        db_file = "Sutra_history.db"
        if not os.path.exists(db_file):
            safe_print(f"Error: Local database {db_file} does not exist. Run sync first.")
            return
            
        conn = sqlite3.connect(db_file)
        cursor = conn.cursor()
        try:
            # Query virtual FTS5 search index table.
            cursor.execute("""
                SELECT visits.visit_time_local, visits.browser, visits.profile, visits.title, visits.url
                FROM visits_fts
                JOIN visits ON visits.id = visits_fts.rowid
                WHERE visits_fts MATCH ?
                ORDER BY rank
                LIMIT 50
            """, (query,))
            results = cursor.fetchall()
        except Exception as e:
            safe_print(f"Database query error during search: {e}")
            results = []
        finally:
            conn.close()
            
        if not results:
            safe_print(f"No results found for search query: '{query}'")
            return
            
        safe_print("=" * 120)
        safe_print(f"SEARCH RESULTS FOR: '{query}' (limit 50)")
        safe_print("=" * 120)
        safe_print(f"{'Date & Time':<20} | {'Browser (Profile)':<20} | {'Title':<40} | {'URL'}")
        safe_print("-" * 120)
        
        for time_str, browser, profile, title, url in results:
            title_str = title if title else ""
            if len(title_str) > 40:
                title_str = title_str[:37] + "..."
            browser_info = f"{browser} ({profile})"
            if len(browser_info) > 20:
                browser_info = browser_info[:17] + "..."
            safe_print(f"{time_str:<20} | {browser_info:<20} | {title_str:<40} | {url}")
        safe_print("=" * 120 + "\n")
        return

    history_sources = get_history_paths()
    if not history_sources:
        safe_print("No Chrome or Brave history files found on this machine.")
        return
        
    # Discover profiles and gather their history summaries first.
    profile_summaries = []
    for src in history_sources:
        rows, total_count, err = read_browser_history(src["path"])
        if err:
            status = f"Failed to read ({err})"
        elif rows is None:
            status = "Failed to read"
        elif total_count == 0:
            status = "Empty (0 entries)"
        else:
            status = f"Active ({total_count} total entries, showing top {len(rows)})"
        
        profile_summaries.append({
            "browser": src["browser"],
            "profile": src["profile"],
            "path": src["path"],
            "status": status,
            "rows": rows if rows else []
        })
        
    safe_print("=" * 80)
    safe_print("DETECTED BROWSER PROFILES SUMMARY:")
    safe_print("=" * 80)
    for idx, p in enumerate(profile_summaries, 1):
        safe_print(f"[{idx}] {p['browser']} ({p['profile']}) -> Status: {p['status']}")
    safe_print("=" * 80 + "\n")

    # Sync fetched records to our local SQLite database.
    db_file = "Sutra_history.db"
    inserted = store_in_local_db(profile_summaries, db_file)
    safe_print(f"SQLite Sync: {inserted} new entries stored in {db_file}.")
    safe_print("=" * 80 + "\n")
    
    # Render chronological details for all active profiles discovered.
    active_profiles = [p for p in profile_summaries if "Active" in p["status"]]
    if not active_profiles:
        safe_print("No active browser history records found in any profiles.")
        return
        
    for p in active_profiles:
        safe_print("=" * 80)
        safe_print(f"Browser: {p['browser']} | Profile: {p['profile']}")
        safe_print(f"Path: {p['path']}")
        safe_print(f"Status: {p['status']}")
        safe_print("=" * 80)
        
        safe_print(f"{'Date & Time':<20} | {'Title':<40} | {'URL'}")
        safe_print("-" * 80)
        
        for visit_time, url, title in p["rows"]:
            time_str = chrome_time_to_local_str(visit_time)
            title_str = title if title else ""
            if len(title_str) > 40:
                title_str = title_str[:37] + "..."
            
            safe_print(f"{time_str:<20} | {title_str:<40} | {url}")
        safe_print()

if __name__ == "__main__":
    main()
