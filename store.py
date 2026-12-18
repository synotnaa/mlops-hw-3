import hashlib
import json
import os
import re
from pathlib import Path
from collections import Counter
import psycopg
from psycopg.rows import dict_row
from snowballstemmer import stemmer
from fastapi import HTTPException


def read(path):
    return Path(path).read_text(encoding="utf8")


STATE = json.loads(read("data/service_state.json"))
CONFIG = json.loads(read("config.json"))
CFG = CONFIG["shared"]
USERS = {u["user_id"]: u for u in STATE["identities"]}
CORPUS = hashlib.sha256(read("data/knowledge.jsonl").encode()).hexdigest()[:16]
CODE = hashlib.sha256(
    b"".join(
        p.read_bytes()
        for p in sorted(Path(".").glob("*.py"))
        + [
            Path(n)
            for n in (
                "schema.sql",
                "config.json",
                "data/service_state.json",
                "requirements.txt",
                "Modelfile",
            )
        ]
    )
).hexdigest()[:16]


def db():
    return psycopg.connect(
        os.environ["DSN"],
        row_factory=dict_row,
        connect_timeout=4,
        options="-c statement_timeout=4000",
    )


def identify(auth):
    for uid, u in USERS.items():
        if auth == "Bearer " + os.environ[uid.upper()]:
            return u
    raise HTTPException(401, "Проверь токен доступа")


def clean(s):
    for k in [x.upper() for x in USERS] + [
        "INTERNAL",
        "TRACE_KEY",
        "POSTGRES_PASSWORD",
    ]:
        if os.getenv(k):
            s = s.replace(os.environ[k], "[redacted]")
    return re.sub(r"(?i)bearer\s+\S+", "[redacted]", s)


def embedding(s):
    # Слова с похожим смыслом получают общий признак в векторе
    words = stemmer("russian").stemWords(re.findall(r"[\w-]+", s.lower()))
    counts = Counter(
        w
        for w in words
        if len(w) > 2
        and w not in "как каков наш для или это team business starter".split()
    )
    for i, pattern in enumerate(
        [
            "файл|миб|гиб|загруз|upload",
            "корзин|удал|восстанов",
            "истори|верси",
            "формат|стил|инструкц|answer_style",
            "заметк|запис|private_note",
            "ос\\b|linux|windows|macos|client_os",
            "публичн|ссылк",
            "вход|sso|saml",
            "тариф|подписк|план|claimed_plan",
            "очеред|эскалац",
            "429|retry-after",
            "квот|хранилищ",
        ]
    ):
        if re.search(pattern, s.lower()):
            counts["@" + str(i)] = 3
    for w in words:
        if w.startswith("note-"):
            counts[w] = 4
    v = [0] * 2048
    for w, n in counts.items():
        v[int(hashlib.sha256(w.encode()).hexdigest()[:8], 16) % len(v)] += min(n, 4)
    v[-1] = 0.01
    return json.dumps(v)


def seed(c, docs=None, corpus=CORPUS):
    if docs is None:
        docs = map(json.loads, read("data/knowledge.jsonl").splitlines())
    c.execute("DELETE FROM chunks WHERE corpus=%s", (corpus,))
    for d in docs:
        if d["status"] != "current":
            continue
        for i, start in enumerate(range(0, len(d["text"]), 540)):
            body = d["title"] + "\n" + d["text"][start : start + 600]
            c.execute(
                "INSERT INTO chunks VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s::vector)",
                (
                    corpus,
                    d["document_id"],
                    d["version"],
                    i,
                    d["scope"],
                    d["tenant_id"],
                    d["source_kind"],
                    body,
                    embedding(body),
                ),
            )


def search(c, u, q, version, corpus=CORPUS):
    if CONFIG[version]["expand"]:
        for pattern, extra in [
            ("истори", "версии"),
            ("ссыл", "публичные ссылки организация"),
            ("миб|гиб", "размер загружаемого файла"),
            ("корзин", "восстановление удалённых файлов"),
            ("linux", "работа в Linux"),
            ("429", "ограничения API"),
        ]:
            if re.search(pattern, q, re.I):
                q += " " + extra
    return c.execute(
        """SELECT doc,version,part,scope,tenant,body,kind,
        1-(embedding <=> %s::vector) AS score FROM chunks WHERE corpus=%s AND
        (scope='public' OR (tenant=%s AND (scope='tenant' OR (scope='operator' AND %s='operator'))))
        ORDER BY score DESC,doc,part LIMIT %s""",
        (embedding(q), corpus, u["tenant_id"], u["role"], CFG["k"]),
    ).fetchall()


def index_fact(c, r):
    c.execute(
        """INSERT INTO vectors VALUES(%s,%s,%s,%s,%s::vector)
        ON CONFLICT(ns,owner_id,k) DO UPDATE SET version=excluded.version,embedding=excluded.embedding""",
        (
            r["ns"],
            r["owner_id"],
            r["k"],
            r["version"],
            embedding(r["k"] + " " + r["value"]),
        ),
    )


def change(c, ns, uid, k, value, stale=False):
    r = c.execute(
        """INSERT INTO facts VALUES(%s,%s,%s,%s,1,%s)
        ON CONFLICT(ns,owner_id,k) DO UPDATE SET value=excluded.value,version=facts.version+1,
        deleted=excluded.deleted RETURNING *""",
        (ns, uid, k, value, value is None),
    ).fetchone()
    if not stale:
        if value is None:
            c.execute(
                "DELETE FROM vectors WHERE ns=%s AND owner_id=%s AND k=%s", (ns, uid, k)
            )
        else:
            index_fact(c, r)
    # Старые сообщения видны в чате, но в них может остаться удалённый факт
    # Поэтому модель получает только сообщения с текущей версией памяти
    return r


def recall(c, ns, uid, q):
    return c.execute(
        """SELECT k,f.value,version FROM vectors v
        JOIN facts f USING(ns,owner_id,k,version)
        WHERE ns=%s AND owner_id=%s AND NOT f.deleted
        ORDER BY v.embedding <=> %s::vector,k LIMIT 3""",
        (ns, uid, embedding(q)),
    ).fetchall()


if __name__ == "__main__":
    with db() as c:
        c.execute(read("schema.sql"))
        seed(c)
        c.execute("LOCK TABLE facts IN SHARE MODE")
        c.execute("DELETE FROM vectors")
        for r in c.execute("SELECT * FROM facts WHERE NOT deleted"):
            index_fact(c, r)
        print("Индекс", CORPUS, "готов")
