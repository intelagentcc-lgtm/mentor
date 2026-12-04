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
FOLLOW_UP = re.compile(
    r"\b(?:it|they|those|that again|step (?:one|two|three|\d+)|"
    r"(?:first|second|third|last) (?:step|option|suggestion)|"
    r"(?:this|that|the) (?:plan|project|example|idea|approach|step|suggestion)|"
    r"we discussed|you suggested)\b", re.IGNORECASE
)


def topic_keys(text):
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.split(r"\bfor context,? my coursework includes\b", text, maxsplit=1)[0]
    words = {word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith("ss")
             else word for word in re.findall(r"[^\W\d_]{3,}", text)}
    keys = words - STOP_WORDS
    keys.update(f"@{index}" for index, pattern in enumerate(TOPIC_PATTERNS) if pattern.search(text))
    return keys


def index_turn(db, turn_id, exchange):
    if exchange.get("outcome") == "screened":
        return
    weights = dict.fromkeys(topic_keys(exchange["mentor"]), 1)
    weights.update(dict.fromkeys(topic_keys(exchange["student"]), 3))
    db.executemany("INSERT INTO chat_topics(topic, turn_id, weight) VALUES (?, ?, ?)",
                   ((key, turn_id, weight + key.startswith("@")) for key, weight in weights.items()))


def initialize_topics(db):
    db.execute("BEGIN IMMEDIATE")
    migrated = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_topics'").fetchone()
    db.execute("""
        CREATE TABLE IF NOT EXISTS chat_topics (
            topic TEXT NOT NULL,
            turn_id INTEGER NOT NULL REFERENCES chat_turns(id) ON DELETE CASCADE,
            weight INTEGER NOT NULL,
            PRIMARY KEY (topic, turn_id)
        ) WITHOUT ROWID
    """)
    db.execute("CREATE INDEX IF NOT EXISTS chat_topics_turn ON chat_topics(turn_id)")
    db.execute("""
        CREATE INDEX IF NOT EXISTS chat_turns_project_recent ON chat_turns(
            coalesce(json_extract(exchange, '$.projectId'), ''), recorded_at DESC, id DESC
        ) WHERE coalesce(json_extract(exchange, '$.outcome'), '') <> 'screened'
    """)
    if not migrated:
        for row in db.execute("SELECT id, exchange FROM chat_turns"):
            index_turn(db, row["id"], json.loads(row["exchange"]))


def recall(db, questions, project_id, session_id):
    # General chats can recall prior topics from any project. Active projects are scoped.
    project = "coalesce(json_extract(exchange, '$.projectId'), '') = ?"
    eligible = "coalesce(json_extract(exchange, '$.outcome'), '') <> 'screened'"
    recent = db.execute(f"""
        SELECT id, exchange FROM chat_turns WHERE {eligible} AND {project}
        ORDER BY recorded_at DESC, id DESC LIMIT 3
    """, (project_id,)).fetchall()
    latest = json.loads(recent[0]["exchange"]) if recent else {}
    current = next((row for row in recent if json.loads(row["exchange"]).get("sessionId") == session_id), None)
    limit = min(6, max(3, len(questions)))
    chosen = {}
    for number, question in enumerate(questions, start=1):
        keys = sorted(topic_keys(question))
        matches = []
        if keys:
            placeholders = ", ".join("?" for _ in keys)
            scope = f"WHERE {project}" if project_id else ""
            params = [*keys]
            if project_id:
                params.append(project_id)
            params.extend((session_id, limit))
            matches = db.execute(f"""
                WITH ranked AS (
                    SELECT turn_id, sum(weight) AS score FROM chat_topics
                    WHERE topic IN ({placeholders}) GROUP BY turn_id HAVING sum(weight) >= 2
                )
                SELECT id, exchange FROM ranked JOIN chat_turns ON id = turn_id {scope}
                ORDER BY score DESC, json_extract(exchange, '$.sessionId') = ? DESC,
                         recorded_at DESC, id DESC LIMIT ?
            """, params).fetchall()
        if not matches and (latest.get("outcome") == "clarifying" or FOLLOW_UP.search(question)):
            if latest.get("outcome") == "clarifying":
                matches = [recent[0]]
            elif current:
                matches = [current]
        for row in matches[:limit if len(questions) == 1 else 1]:
            if row["id"] not in chosen and len(chosen) >= limit:
                continue
            turn = chosen.setdefault(row["id"], json.loads(row["exchange"]))
            if len(questions) > 1:
                turn.setdefault("appliesToQuestions", []).append(number)
    if not chosen and project_id and len(questions) == 1:
        return [json.loads(row["exchange"]) for row in recent]
    return list(chosen.values())
