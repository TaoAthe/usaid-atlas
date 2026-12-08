"""
USAID Atlas - step 2: embeddings, related documents, summaries.

Writes data/enrich.db (kept apart from atlas.db so re-running step 1 never wipes this work).
Resumable: stop it any time; the next run picks up where it left off.

  python build\\enrich.py                   embeddings + related + summaries
  python build\\enrich.py --embed-only
  python build\\enrich.py --summaries-only --model ollama/glm-5.2:cloud
  python build\\enrich.py --redo-summaries   rewrite all summaries (e.g. after switching model)
"""
import argparse, os, re, sqlite3, sys, time
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ATLAS = os.path.dirname(HERE)
sys.path.insert(0, ATLAS)
from llm import chat, embed, load_config

REPO_DB = os.path.join(os.path.dirname(ATLAS), "usaid-files-data", "usaid_files.sqlite")
OUT_DB = os.path.join(ATLAS, "data", "enrich.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, doc_id TEXT, page INT, seq INT,
  text TEXT, vec BLOB);
CREATE INDEX IF NOT EXISTS ix_chunks_doc ON chunks(doc_id);
CREATE TABLE IF NOT EXISTS doc_vecs(doc_id TEXT PRIMARY KEY, vec BLOB);
CREATE TABLE IF NOT EXISTS related(doc_id TEXT, other_id TEXT, score REAL, rank INT);
CREATE INDEX IF NOT EXISTS ix_rel ON related(doc_id);
CREATE TABLE IF NOT EXISTS summaries(doc_id TEXT PRIMARY KEY, summary TEXT, model TEXT, made TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""
WORDS, OVERLAP = 300, 50


def chunk_page(text):
    w = re.sub(r"[ \t]+", " ", text).split(" ")
    w = [x for x in w if x]
    if len(w) <= WORDS + OVERLAP:
        return [" ".join(w)] if len(w) >= 8 else []
    out, i = [], 0
    while i < len(w):
        out.append(" ".join(w[i:i + WORDS]))
        i += WORDS - OVERLAP
    return out


def do_embeddings(db, src, cfg):
    done = {r[0] for r in db.execute("SELECT DISTINCT doc_id FROM chunks")}
    docs = [r[0] for r in src.execute("SELECT id FROM documents ORDER BY id")]
    todo = [d for d in docs if d not in done]
    print(f"Embeddings: {len(done)} documents done, {len(todo)} to go  (model {cfg['embed_model']})")
    t0 = time.time()
    for n, did in enumerate(todo, 1):
        items = []
        for page, text in src.execute("SELECT page,text FROM pages WHERE doc_id=? ORDER BY page", (did,)):
            for seq, c in enumerate(chunk_page(text or "")):
                items.append((page, seq, c))
        for b in range(0, len(items), 32):
            batch = items[b:b + 32]
            vecs = embed([c for _, _, c in batch], "document", cfg)
            db.executemany("INSERT INTO chunks(doc_id,page,seq,text,vec) VALUES(?,?,?,?,?)",
                           [(did, p, s, c, np.asarray(v, np.float32).tobytes()) for (p, s, c), v in zip(batch, vecs)])
        db.commit()
        if n % 20 == 0 or n == len(todo):
            print(f"  {n}/{len(todo)}  ({time.time() - t0:.0f}s)", flush=True)


def do_related(db):
    rows = db.execute("SELECT doc_id, vec FROM chunks").fetchall()
    if not rows:
        return
    by = {}
    for did, v in rows:
        by.setdefault(did, []).append(np.frombuffer(v, np.float32))
    ids = sorted(by)
    M = np.stack([np.mean(by[d], axis=0) for d in ids])
    M /= np.linalg.norm(M, axis=1, keepdims=True) + 1e-9
    db.execute("DELETE FROM doc_vecs")
    db.execute("DELETE FROM related")
    db.executemany("INSERT INTO doc_vecs VALUES(?,?)", [(d, M[i].tobytes()) for i, d in enumerate(ids)])
    S = M @ M.T
    np.fill_diagonal(S, -1)
    out = []
    for i, d in enumerate(ids):
        for rank, j in enumerate(np.argsort(-S[i])[:12], 1):
            out.append((d, ids[j], float(S[i, j]), rank))
    db.executemany("INSERT INTO related VALUES(?,?,?,?)", out)
    db.commit()
    print(f"Related documents: top 12 for each of {len(ids)} documents")


PROMPT = """Summarize this document for a research index. Use only the text below; do not guess, add outside facts, or give opinions.
Write 2 to 4 plain sentences (under 90 words): what the document is, who is involved (people and organizations by name), what it reports, asks for or proposes, and any dates or places it names. Output only the summary.

Title: {title}
Type: {type}
Index description: {about}

Text{trunc}:
{text}"""


def do_summaries(db, src, cfg, model, redo):
    have = {r[0] for r in db.execute("SELECT doc_id FROM summaries")} if not redo else set()
    docs = src.execute("SELECT id,title_on_usaid_gov,type_on_usaid_gov,what_the_document_is FROM documents ORDER BY id").fetchall()
    todo = [d for d in docs if d[0] not in have]
    print(f"Summaries with {model}: {len(docs) - len(todo)} done, {len(todo)} to go")
    t0, fails = time.time(), 0
    for n, (did, title, typ, about) in enumerate(todo, 1):
        text = "\n".join(t or "" for (t,) in src.execute("SELECT text FROM pages WHERE doc_id=? ORDER BY page", (did,)))
        text = re.sub(r"[ \t]+", " ", text)
        limit = 14000
        trunc = " (first part only; the document is longer)" if len(text) > limit else ""
        try:
            s = chat(model, [{"role": "user", "content": PROMPT.format(title=title, type=typ, about=about,
                                                                        text=text[:limit], trunc=trunc)}], cfg)
        except Exception as e:
            fails += 1
            print(f"  ! {did}: {e}")
            if fails >= 5 and fails == n:
                sys.exit("Model keeps failing - check that it is running / signed in, then re-run.")
            continue
        db.execute("INSERT OR REPLACE INTO summaries VALUES(?,?,?,datetime('now'))", (did, s, model))
        db.commit()
        if n % 10 == 0 or n == len(todo):
            el = time.time() - t0
            print(f"  {n}/{len(todo)}  ({el:.0f}s, ~{el / n * (len(todo) - n) / 60:.0f} min left)", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--embed-only", action="store_true")
    ap.add_argument("--summaries-only", action="store_true")
    ap.add_argument("--redo-summaries", action="store_true")
    ap.add_argument("--model", help="override the summary model, e.g. ollama/glm-5.2:cloud")
    ap.add_argument("--limit", type=int, default=0, help="summaries: only this many (for a test)")
    a = ap.parse_args()
    cfg = load_config()
    src = sqlite3.connect(f"file:{REPO_DB}?mode=ro", uri=True)
    db = sqlite3.connect(OUT_DB)
    db.executescript(SCHEMA)
    if not a.summaries_only:
        do_embeddings(db, src, cfg)
        do_related(db)
    if not a.embed_only:
        model = a.model or cfg["models"]["summary"]
        if a.limit:
            global_docs = src.execute("SELECT id FROM documents ORDER BY id LIMIT ?", (a.limit,)).fetchall()
            keep = {d for (d,) in global_docs}
            have = {r[0] for r in db.execute("SELECT doc_id FROM summaries")}
            if keep <= have and not a.redo_summaries:
                print("test docs already summarized")
            else:
                _src = src
                class Lim:                                  # tiny wrapper: restrict documents for a test run
                    def execute(self, q, p=()):
                        if q.startswith("SELECT id,title_on_usaid_gov"):
                            q = q.replace("ORDER BY id", f"ORDER BY id LIMIT {a.limit}")
                        return _src.execute(q, p)
                do_summaries(db, Lim(), cfg, model, a.redo_summaries)
        else:
            do_summaries(db, src, cfg, model, a.redo_summaries)
    db.close()
    print("done ->", OUT_DB)


if __name__ == "__main__":
    main()
