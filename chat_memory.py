"""Index mentoring topics and retrieve relevant local exchanges."""
import json
import re
import unicodedata

STOP_WORDS = set("""
    about after again also another because before both can could different earlier first from
    have help here how into just like more much new next other over please return returning
    same should since some than that the their them then there these they this those through
    time want was were what when where which while will with would you your
    year course coursework grade grades session sessions previous topic topics talk discussed
    change switch switching thinking try know show using use learn learning practice explore
    exploring curious interested consider considering suggest beginner small project activity
    idea context mentor student need thing something explain example question answer
    did does doing done make made get got really still about work working worked
    better good best step part stuck start starting understand
    tried trying said say tell happen happened result results compare difference
""".split())
TOPIC_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r"\b(?:bridges?|load tests?|spans?|sag(?:s|ged|ging)?|pennies|weights?)\b",
    r"\b(?:clarinet|rhythms?|beats?|eighth notes?|clap(?:s|ped|ping)?)\b",
    r"\b(?:python|for loops?|loop outputs?|range\s*\(|test inputs?|works for \d+|try zero)\b",
    r"\b(?:primary sources?|firsthand accounts?|bibliograph\w*|textbook chapters?)\b",
    r"\b(?:lighting|shadows?|exposure|framing|camera settings?)\b",
    r"\b(?:recipe scaling|portions?|servings?|half[- ]cup|ingredients?)\b",
    r"\b(?:circuits?|bulbs?|resistors?|current paths?|one (?:route|path))\b",
    r"\b(?:yearbook|portfolios?|captions?|anonymi[sz]\w*|classmates' names)\b",
    r"\b(?:spreadsheet|averages?|analytics|statistics|mean|footage)\b",
    r"\b(?:fractions?|quarters?|halves|equal pieces|paper shapes?|fold(?:s|ed|ing)? the (?:paper|square))\b",
    r"\b(?:garden designs?|sketchbook layouts?|labeled plants?|garden beds?|main paths?)\b",
    r"\b(?:article openings?|first paragraphs?|opening scenes?|background information|leads?)\b",
))
# Equivalent terms and closely related concepts help when students change wording.
TOPIC_ALIASES = {
    "photosynthesis": r"photosynthesi[sz]\w*|(?:plants?|leaves) (?:make|making|produce) (?:their own )?(?:food|sugar)",
    "plant-growth": r"(?:plant|seedling) growth|seedlings?|germinat\w*|(?:grow|growing) (?:beans|plants)",
    "linear-equations": r"linear equations?|slope[- ]intercept|rise over run|y[- ]intercepts?",
    "essay-argument": r"thesis statements?|topic sentences?|counterarguments?|argumentative essays?",
    "cell-division": r"cell division|mitosis|cells? divid\w*",
    "probability": r"probabilit\w*|likelihood|chance of",
    "geometry-area": r"surface area|area of|square units",
}
ALIAS_PATTERNS = {name: re.compile(rf"\b(?:{pattern})\b") for name, pattern in TOPIC_ALIASES.items()}
FOLLOW_UP = re.compile(
    r"^(?:why|how|yes|no|the (?:first|second|third|last) one)[?.! ]*$|"
    r"\b(?:it|they|those|that again|step (?:one|two|three|\d+)|"
    r"(?:first|second|third|last) (?:step|option|suggestion)|"
    r"(?:this|that|the) (?:plan|project|example|idea|approach|step|suggestion)|"
    r"we discussed|you suggested)\b", re.IGNORECASE
)
PROJECT = "coalesce(json_extract(exchange, '$.projectId'), '')"
SESSION = "coalesce(json_extract(exchange, '$.sessionId'), '')"
ELIGIBLE = "coalesce(json_extract(exchange, '$.outcome'), '') <> 'screened'"
CHAT_DATE = "coalesce(recorded_at, '')"
INDEX_VERSION = "2"


def topic_keys(text):
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.split(r"\bfor context,? my coursework includes\b", text, maxsplit=1)[0]
    words = set(re.findall(r"[^\W\d_]{3,}", text)) - STOP_WORDS
    keys = {word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "is", "us"))
            else word for word in words}
    keys.difference_update(STOP_WORDS)
    keys.update(f"@{index}" for index, pattern in enumerate(TOPIC_PATTERNS) if pattern.search(text))
    keys.update(f"@{name}" for name, pattern in ALIAS_PATTERNS.items() if pattern.search(text))
    return keys


def latest_in_session(db, project_id, session_id, before_id=None):
    if not session_id:
        return None
    older = "AND id < ?" if before_id is not None else ""
    params = (project_id, session_id) if before_id is None else (project_id, session_id, before_id)
    return db.execute(f"""
        SELECT id, exchange FROM chat_turns WHERE {ELIGIBLE} AND {PROJECT} = ? AND {SESSION} = ? {older}
        ORDER BY recorded_at DESC, id DESC LIMIT 1
    """, params).fetchone()


def index_turn(db, turn_id, exchange):
    if exchange.get("outcome") == "screened":
        return
    student_keys = topic_keys(exchange["student"])
    weights = {key: 1 + key.startswith("@") for key in topic_keys(exchange["mentor"])}
    weights.update({key: 3 + key.startswith("@") for key in student_keys})
    student = exchange["student"]
    follow_up = FOLLOW_UP.search(student)
    short_answer = len(student_keys) <= 4 and "?" not in student
    if follow_up or short_answer:
        prior = latest_in_session(db, exchange.get("projectId", ""), exchange.get("sessionId", ""), turn_id)
        if prior and (follow_up or json.loads(prior["exchange"]).get("outcome") == "clarifying"):
            for row in db.execute("""
                SELECT term FROM chat_topics JOIN chat_topic_terms ON topic_id = chat_topic_terms.id
                WHERE turn_id = ? AND weight >= 3
            """, (prior["id"],)):
                weights[row["term"]] = max(weights.get(row["term"], 0), 2)
    db.executemany("INSERT INTO chat_topic_terms(term) VALUES (?) ON CONFLICT(term) DO NOTHING",
                   ((key,) for key in weights))
    db.executemany("""
        INSERT INTO chat_topics(topic_id, turn_id, weight)
        SELECT id, ?, ? FROM chat_topic_terms WHERE term = ?
    """, ((turn_id, weight, key) for key, weight in weights.items()))


def initialize_topics(db):
    db.execute("BEGIN IMMEDIATE")
    db.execute("CREATE TABLE IF NOT EXISTS chat_topic_index (version TEXT PRIMARY KEY)")
    current = db.execute("SELECT 1 FROM chat_topic_index WHERE version = ?", (INDEX_VERSION,)).fetchone()
    legacy = any(row["name"] == "topic" for row in db.execute("PRAGMA table_info(chat_topics)"))
    if legacy:
        db.execute("ALTER TABLE chat_topics RENAME TO chat_topics_legacy")
    db.execute("""
        CREATE TABLE IF NOT EXISTS chat_topic_terms (
            id INTEGER PRIMARY KEY,
            term TEXT NOT NULL UNIQUE
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS chat_topics (
            topic_id INTEGER NOT NULL REFERENCES chat_topic_terms(id),
            turn_id INTEGER NOT NULL REFERENCES chat_turns(id) ON DELETE CASCADE,
            weight INTEGER NOT NULL,
            PRIMARY KEY (topic_id, turn_id)
        ) WITHOUT ROWID
    """)
    if legacy:
        if current:
            db.execute("INSERT INTO chat_topic_terms(term) SELECT DISTINCT topic FROM chat_topics_legacy")
            db.execute("""
                INSERT INTO chat_topics(topic_id, turn_id, weight)
                SELECT id, turn_id, weight FROM chat_topics_legacy JOIN chat_topic_terms ON term = topic
            """)
        db.execute("DROP TABLE chat_topics_legacy")
    db.execute("CREATE INDEX IF NOT EXISTS chat_topics_turn ON chat_topics(turn_id)")
    db.execute(f"""
        CREATE INDEX IF NOT EXISTS chat_turns_project_page ON chat_turns(
            {PROJECT}, {CHAT_DATE} DESC, id DESC
        ) WHERE {ELIGIBLE}
    """)
    db.execute(f"""
        CREATE INDEX IF NOT EXISTS chat_turns_session_recent ON chat_turns(
            {PROJECT}, {SESSION}, recorded_at DESC, id DESC
        ) WHERE {ELIGIBLE}
    """)
    if not current:
        db.execute("DELETE FROM chat_topics")
        db.execute("DELETE FROM chat_topic_terms")
        for row in db.execute("SELECT id, exchange FROM chat_turns ORDER BY id"):
            index_turn(db, row["id"], json.loads(row["exchange"]))
        db.execute("DELETE FROM chat_topic_index")
        db.execute("INSERT INTO chat_topic_index VALUES (?)", (INDEX_VERSION,))


def history_page(db, project_id, before=None, limit=25):
    boundary = ""
    params = [project_id]
    if before is not None:
        cursor = db.execute(f"""
            SELECT {CHAT_DATE} AS date FROM chat_turns
            WHERE id = ? AND {PROJECT} = ? AND {ELIGIBLE}
        """, (before, project_id)).fetchone()
        if cursor is None:
            raise ValueError("Chat history changed. Reload the latest exchanges.")
        boundary = f"AND ({CHAT_DATE}, id) < (?, ?)"
        params.extend((cursor["date"], before))
    rows = db.execute(f"""
        SELECT id, exchange FROM chat_turns WHERE {PROJECT} = ? AND {ELIGIBLE} {boundary}
        ORDER BY {CHAT_DATE} DESC, id DESC LIMIT ?
    """, (*params, limit + 1)).fetchall()
    page = rows[:limit]
    return {
        "turns": [json.loads(row["exchange"]) for row in reversed(page)],
        "before": page[-1]["id"] if len(rows) > limit else None,
        "hasHistory": bool(page) or db.execute("SELECT 1 FROM chat_turns LIMIT 1").fetchone() is not None,
    }


def topic_matches(db, keys, project_id, session_id, limit):
    if not keys:
        return []
    placeholders = ", ".join("?" for _ in keys)
    scope = f"WHERE {PROJECT} = ?" if project_id else ""
    params = [*sorted(keys), *([project_id] if project_id else []), session_id, limit]
    return db.execute(f"""
        WITH matches AS (
            SELECT term, turn_id, weight, count(*) OVER (PARTITION BY term) AS frequency
            FROM chat_topic_terms JOIN chat_topics ON chat_topic_terms.id = topic_id
            WHERE term IN ({placeholders})
        ), ranked AS (
            SELECT turn_id,
                   sum(weight * CASE WHEN substr(term, 1, 1) = '@' THEN 2.0 ELSE 1.0 END
                       / (1 + frequency)) AS score
            FROM matches GROUP BY turn_id HAVING sum(weight) >= 3
        )
        SELECT id, exchange FROM ranked JOIN chat_turns ON id = turn_id {scope}
        ORDER BY score DESC, {SESSION} = ? DESC, recorded_at DESC, id DESC LIMIT ?
    """, params).fetchall()


def recall(db, questions, project_id, session_id):
    # General chats can recall related topics from any project. Active projects are scoped.
    current = latest_in_session(db, project_id, session_id)
    awaiting = current and json.loads(current["exchange"]).get("outcome") == "clarifying"
    limit = min(6, max(3, len(questions)))
    chosen = {}
    for number, question in enumerate(questions, start=1):
        matches = topic_matches(db, topic_keys(question), project_id, session_id, limit)
        follow_up = FOLLOW_UP.search(question)
        if current and ((follow_up and not matches) or (awaiting and number == 1)):
            matches = [current, *(row for row in matches if row["id"] != current["id"])]
        for row in matches[:limit if len(questions) == 1 else 1]:
            if row["id"] not in chosen and len(chosen) >= limit:
                continue
            turn = chosen.setdefault(row["id"], json.loads(row["exchange"]))
            if len(questions) > 1:
                turn.setdefault("appliesToQuestions", []).append(number)
    return list(chosen.values())
