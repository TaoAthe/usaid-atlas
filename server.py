"""
USAID Atlas - local app server.

  .\\.venv\\Scripts\\python.exe server.py        then open http://localhost:8765

Reads (never writes):  ../usaid-files-data/usaid_files.sqlite, data/atlas.db, data/enrich.db
Writes only:           data/decisions.db  (your merge decisions; survives rebuilds)
Standard library + numpy.
"""
import json, mimetypes, os, re, sqlite3, sys, threading, time, traceback, urllib.parse
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

ATLAS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ATLAS)
import llm

REPO = os.path.join(os.path.dirname(ATLAS), "usaid-files-data")
REPO_DB = os.path.join(REPO, "usaid_files.sqlite")
ATLAS_DB = os.path.join(ATLAS, "data", "atlas.db")
ENRICH_DB = os.path.join(ATLAS, "data", "enrich.db")
DECISIONS_DB = os.path.join(ATLAS, "data", "decisions.db")
STATIC = os.path.join(ATLAS, "app")
PORT = int(os.environ.get("ATLAS_PORT", "8765"))
USAID_DC = (-77.0286, 38.8858)
GRADE_WORDS = {"A_funded": "paid for", "B_done": "done", "C_proposed": "proposed", "D_discussed": "discussed"}


def ro(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def norm(s):
    s = (s or "").replace("’", "'").strip().strip(".,;:'\"()[]")
    s = re.sub(r"^the\s+", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).lower()


def ekey(name, typ):
    return f"{typ}:{norm(name)}"


class State:
    """Everything the app needs, held in memory and rebuilt after merge decisions."""

    def __init__(self):
        self.lock = threading.Lock()
        self.repo, self.atlas = ro(REPO_DB), ro(ATLAS_DB)
        self.enrich = ro(ENRICH_DB) if os.path.exists(ENRICH_DB) else None
        self.dec = sqlite3.connect(DECISIONS_DB, check_same_thread=False)
        self.dec.executescript("""CREATE TABLE IF NOT EXISTS merge_decisions(
            keep_key TEXT, merge_key TEXT, decision TEXT, decided TEXT, PRIMARY KEY(keep_key, merge_key));""")
        self.load_static()
        self.rebuild()

    # ---------------------------------------------------- loaded once
    def load_static(self):
        A, R = self.atlas, self.repo
        self.ents = {r["id"]: dict(r) for r in A.execute("SELECT * FROM entities")}
        self.key_to_id = {}
        for e in self.ents.values():
            self.key_to_id.setdefault(ekey(e["name"], e["type"]), e["id"])
        self.places = {r["entity_id"]: dict(r) for r in A.execute("SELECT * FROM places")}
        self.docs = {}
        summaries = {}
        if self.enrich:
            summaries = {r["doc_id"]: (r["summary"], r["model"]) for r in self.enrich.execute("SELECT * FROM summaries")}
        for r in A.execute("SELECT * FROM docs"):
            d = dict(r)
            s = summaries.get(d["id"])
            d["summary"], d["summary_model"] = (s if s else (None, None))
            self.docs[d["id"]] = d
        self.rows = {}
        for r in R.execute("""SELECT uid,doc_id,page,quote,what,counterpart,usaid_unit,country,activity,grade,
                              amount_printed,award_printed,period_printed FROM rows"""):
            self.rows[r["uid"]] = dict(r)
        # row dates: event date if parsed, else the document's date
        ev = {}
        for r in A.execute("SELECT row_uid, iso, certainty FROM dates WHERE kind='event' AND iso IS NOT NULL"):
            ev[r["row_uid"]] = (r["iso"], r["certainty"])
        for uid, row in self.rows.items():
            if uid in ev:
                row["date"], row["date_kind"] = ev[uid][0], "event-" + ev[uid][1]
            else:
                row["date"], row["date_kind"] = self.docs.get(row["doc_id"], {}).get("doc_date"), "document"
        self.links = [dict(r) for r in A.execute("SELECT * FROM links")]
        self.l_doc, self.l_ent, self.l_msg = defaultdict(list), defaultdict(list), defaultdict(list)
        for l in self.links:
            if l["doc_id"]:
                self.l_doc[l["doc_id"]].append(l)
            self.l_ent[l["entity_id"]].append(l)
            if l["message_id"]:
                self.l_msg[l["message_id"]].append(l)
        self.threads = {r["id"]: dict(r) for r in A.execute("SELECT * FROM threads")}
        # semantic index
        self.chunks, self.chunk_vecs = [], None
        if self.enrich:
            vecs = []
            for r in self.enrich.execute("SELECT id,doc_id,page,text,vec FROM chunks"):
                self.chunks.append((r["doc_id"], r["page"], r["text"]))
                vecs.append(np.frombuffer(r["vec"], np.float32))
            if vecs:
                M = np.stack(vecs)
                self.chunk_vecs = M / (np.linalg.norm(M, axis=1, keepdims=True) + 1e-9)
            self.related = defaultdict(list)
            for r in self.enrich.execute("SELECT doc_id,other_id,score FROM related ORDER BY doc_id,rank"):
                self.related[r["doc_id"]].append((r["other_id"], r["score"]))
        else:
            self.related = {}

    # ---------------------------------------- rebuilt on merge decisions
    def rebuild(self):
        with self.lock:
            parent = {i: i for i in self.ents}

            def find(x):
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            for keep_key, merge_key, dec in self.dec.execute("SELECT keep_key,merge_key,decision FROM merge_decisions"):
                if dec != "merge":
                    continue
                a, b = self.key_to_id.get(keep_key), self.key_to_id.get(merge_key)
                if a and b:
                    ra, rb = find(a), find(b)
                    if ra != rb:
                        parent[rb] = ra
            self.canon = {i: find(i) for i in self.ents}
            self.aliases = defaultdict(list)
            for i, c in self.canon.items():
                if i != c:
                    self.aliases[c].append(self.ents[i]["name"])

            e_docs, e_rows, e_msgs = defaultdict(set), defaultdict(set), defaultdict(set)
            row_ents, doc_places = defaultdict(set), defaultdict(set)
            for l in self.links:
                c = self.canon[l["entity_id"]]
                if l["doc_id"]:
                    e_docs[c].add(l["doc_id"])
                if l["row_uid"]:
                    e_rows[c].add(l["row_uid"])
                    row_ents[l["row_uid"]].add(c)
                if l["message_id"]:
                    e_msgs[c].add(l["message_id"])
                if l["kind"] == "place" and l["doc_id"]:
                    doc_places[l["doc_id"]].add(c)
            self.e_docs, self.e_rows, self.e_msgs, self.row_ents = e_docs, e_rows, e_msgs, row_ents

            # place coordinates by canonical id (a merged place keeps its first coordinates)
            pc = {}
            for eid, p in self.places.items():
                pc.setdefault(self.canon[eid], p)
            self.place_coords = pc

            # arcs: one per (row, destination place); origin = counterpart HQs, else USAID Washington
            arcs = []
            for uid, row in self.rows.items():
                ents = row_ents.get(uid, set())
                dests = [e for e in ents if self.ents[e]["type"] == "PLACE" and e in pc]
                if not dests:
                    continue
                origins = [(e, pc[e]) for e in ents if self.ents[e]["type"] == "ORG" and e in pc and pc[e]["place_kind"] == "hq"]
                if not origins:
                    origins = [(None, dict(lon=USAID_DC[0], lat=USAID_DC[1], matched="USAID, Washington DC"))]
                for d in dests:
                    for oid, o in origins[:3]:
                        p = pc[d]
                        if abs(p["lon"] - o["lon"]) < 0.01 and abs(p["lat"] - o["lat"]) < 0.01:
                            continue
                        arcs.append(dict(u=uid, d=row["doc_id"], g=row["grade"], t=row["date"], tk=row["date_kind"],
                                         f=[round(o["lon"], 3), round(o["lat"], 3)], to=[round(p["lon"], 3), round(p["lat"], 3)],
                                         fn=o.get("matched") or "", tn=self.ents[d]["name"], e=sorted(ents)))
            self.arcs = arcs
            self.doc_places = doc_places
            self._boot = None

    # ------------------------------------------------------- payloads
    def bootstrap(self):
        if self._boot:
            return self._boot
        ents = []
        for c in set(self.canon.values()):
            e = self.ents[c]
            if e["type"] == "GROUP":
                continue
            nd = len(self.e_docs.get(c, ()))
            if nd == 0:
                continue
            p = self.place_coords.get(c)
            ents.append(dict(id=c, name=e["name"], type=e["type"], cat=e["category"] or "",
                             docs=nd, rows=len(self.e_rows.get(c, ())), msgs=len(self.e_msgs.get(c, ())),
                             aliases=self.aliases.get(c, []),
                             ll=[p["lon"], p["lat"]] if p else None, pk=p["place_kind"] if p else None))
        ents.sort(key=lambda x: -x["docs"])
        docs = [dict(id=d["id"], title=d["title"], type=d["type"], date=d["doc_date"], ds=d["date_source"],
                     thumb=d["thumb"], about=d["about"], summary=d["summary"], sm=d["summary_model"],
                     rows=d["rows"], batch=d["batch"]) for d in self.docs.values()]
        e_docs = {c: sorted(v) for c, v in self.e_docs.items() if self.ents[c]["type"] != "GROUP"}
        dates = [dict(r) for r in self.atlas.execute(
            "SELECT iso, kind, certainty, doc_id, row_uid, message_id FROM dates WHERE iso IS NOT NULL")]
        self._boot = dict(entities=ents, docs=docs, arcs=self.arcs, e_docs=e_docs,
                          doc_places={k: sorted(v) for k, v in self.doc_places.items()},
                          dates=dates, grades=GRADE_WORDS, usaid_dc=USAID_DC,
                          pending_merges=self.pending_count())
        return self._boot

    def pending_count(self):
        decided = {(a, b) for a, b in self.dec.execute("SELECT keep_key,merge_key FROM merge_decisions")}
        n = 0
        for s in self.atlas.execute("SELECT keep_id,merge_id FROM merge_suggestions"):
            k = (self.key(s["keep_id"]), self.key(s["merge_id"]))
            if k not in decided and (k[1], k[0]) not in decided:
                n += 1
        return n

    def key(self, eid):
        e = self.ents[eid]
        return ekey(e["name"], e["type"])

    def pending(self, limit=500):
        decided = {(a, b) for a, b in self.dec.execute("SELECT keep_key,merge_key FROM merge_decisions")}
        out = []
        for s in self.atlas.execute("SELECT * FROM merge_suggestions ORDER BY score DESC"):
            k = (self.key(s["keep_id"]), self.key(s["merge_id"]))
            if k in decided or (k[1], k[0]) in decided:
                continue
            a, b = self.ents[s["keep_id"]], self.ents[s["merge_id"]]
            out.append(dict(id=s["id"], score=s["score"], reason=s["reason"],
                            keep=dict(id=a["id"], name=a["name"], type=a["type"], docs=a["n_docs"], sample=self.sample(a["id"])),
                            merge=dict(id=b["id"], name=b["name"], type=b["type"], docs=b["n_docs"], sample=self.sample(b["id"]))))
            if len(out) >= limit:
                break
        return out

    def sample(self, eid):
        """a few document titles the name appears in, so you can judge the merge"""
        ds = list({l["doc_id"] for l in self.l_ent[eid] if l["doc_id"]})[:3]
        return [self.docs[d]["title"][:90] for d in ds if d in self.docs]

    def decide(self, sid, decision):
        s = self.atlas.execute("SELECT * FROM merge_suggestions WHERE id=?", (sid,)).fetchone()
        if not s:
            return False
        self.dec.execute("INSERT OR REPLACE INTO merge_decisions VALUES(?,?,?,datetime('now'))",
                         (self.key(s["keep_id"]), self.key(s["merge_id"]), decision))
        self.dec.commit()
        return True

    def manual_merge(self, keep_id, merge_id):
        self.dec.execute("INSERT OR REPLACE INTO merge_decisions VALUES(?,?,?,datetime('now'))",
                         (self.key(keep_id), self.key(merge_id), "merge"))
        self.dec.commit()

    def doc(self, did):
        d = self.docs.get(did)
        if not d:
            return None
        rows = sorted([r for r in self.rows.values() if r["doc_id"] == did], key=lambda r: (r["page"] or 0))
        msgs = [dict(r) for r in self.atlas.execute("SELECT * FROM messages WHERE doc_id=? ORDER BY sent", (did,))]
        rel = [dict(id=o, score=round(s, 3), title=self.docs[o]["title"], type=self.docs[o]["type"],
                    date=self.docs[o]["doc_date"], thumb=self.docs[o]["thumb"]) for o, s in self.related.get(did, []) if o in self.docs]
        ents = defaultdict(int)
        for l in self.l_doc[did]:
            ents[self.canon[l["entity_id"]]] += 1
        ent_list = sorted([dict(id=c, name=self.ents[c]["name"], type=self.ents[c]["type"], n=n)
                           for c, n in ents.items() if self.ents[c]["type"] != "GROUP"], key=lambda x: -x["n"])
        f = d["file"] or ""
        return dict(doc={k: d[k] for k in ("id", "title", "type", "pages", "doc_date", "date_source", "thumb",
                                           "about", "summary", "summary_model", "batch")},
                    is_pdf=f.lower().endswith(".pdf"),
                    usaid_url=self.repo.execute("SELECT address_on_usaid_gov FROM documents WHERE id=?", (did,)).fetchone()[0],
                    rows=[dict(r, grade_words=GRADE_WORDS.get(r["grade"], r["grade"])) for r in rows],
                    messages=msgs, related=rel, entities=ent_list[:80],
                    threads=sorted({m["thread_id"] for m in msgs}))

    def doc_text(self, did):
        return [dict(page=r["page"], source=r["source"], text=r["text"])
                for r in self.repo.execute("SELECT page,source,text FROM pages WHERE doc_id=? ORDER BY page", (did,))]

    def thread(self, tid):
        msgs = [dict(r) for r in self.atlas.execute(
            "SELECT * FROM messages WHERE thread_id=? ORDER BY sent", (tid,))]
        for m in msgs:
            m["people"] = [dict(name=self.ents[self.canon[l["entity_id"]]]["name"], role=l["kind"], id=self.canon[l["entity_id"]])
                           for l in self.l_msg[m["id"]] if self.ents[l["entity_id"]]["type"] == "PERSON"]
        return dict(thread=self.threads.get(tid), messages=msgs)

    def entity(self, eid):
        c = self.canon.get(eid, eid)
        e = self.ents.get(c)
        if not e:
            return None
        docs = sorted(self.e_docs.get(c, ()), key=lambda d: self.docs[d]["doc_date"] or "")
        co = defaultdict(int)
        for d in docs:
            for cc in {self.canon[l["entity_id"]] for l in self.l_doc[d]}:
                if cc != c and self.ents[cc]["type"] != "GROUP":
                    co[cc] += 1
        top = sorted(co.items(), key=lambda x: -x[1])[:40]
        threads = defaultdict(int)
        for mid in self.e_msgs.get(c, ()):
            r = self.atlas.execute("SELECT thread_id FROM messages WHERE id=?", (mid,)).fetchone()
            if r:
                threads[r[0]] += 1
        return dict(entity=dict(id=c, name=e["name"], type=e["type"], cat=e["category"], aliases=self.aliases.get(c, []),
                                emails=json.loads(e["emails"] or "[]")),
                    docs=[dict(id=d, title=self.docs[d]["title"], date=self.docs[d]["doc_date"], type=self.docs[d]["type"]) for d in docs],
                    rows=len(self.e_rows.get(c, ())),
                    connected=[dict(id=k, name=self.ents[k]["name"], type=self.ents[k]["type"], shared_docs=n) for k, n in top],
                    threads=[dict(id=t, subject=self.threads[t]["subject"], n=n) for t, n in sorted(threads.items(), key=lambda x: -x[1])[:30]])

    # --------------------------------------------------------- search
    def fts(self, q):
        q = q.strip()
        if not q:
            return []
        terms = re.findall(r'"[^"]+"|\S+', q)
        return " ".join(t if t.startswith('"') else '"' + t.replace('"', "") + '"' for t in terms)

    def search(self, q, semantic=True):
        out = dict(q=q, rows=[], pages=[], semantic=[], semantic_error=None)
        f = self.fts(q)
        if f:
            try:
                for r in self.repo.execute("""SELECT r.uid, r.doc_id, r.page, r.what, r.quote, r.grade, bm25(rows_fts) s
                        FROM rows_fts JOIN rows r ON r.rowid = rows_fts.rowid WHERE rows_fts MATCH ? ORDER BY s LIMIT 60""", (f,)):
                    out["rows"].append(dict(r, grade_words=GRADE_WORDS.get(r["grade"], r["grade"]),
                                            title=self.docs.get(r["doc_id"], {}).get("title")))
                for r in self.repo.execute("""SELECT doc_id, page, snippet(pages_fts, 3, '[[', ']]', ' … ', 24) snip, bm25(pages_fts) s
                        FROM pages_fts WHERE pages_fts MATCH ? ORDER BY s LIMIT 80""", (f,)):
                    out["pages"].append(dict(r, title=self.docs.get(r["doc_id"], {}).get("title")))
            except sqlite3.OperationalError as e:
                out["fts_error"] = str(e)
        if semantic and self.chunk_vecs is not None:
            try:
                out["semantic"] = self.semantic(q, 20)
            except Exception as e:
                out["semantic_error"] = f"Ollama embeddings not reachable ({e})"
        return out

    def semantic(self, q, k=20):
        v = np.asarray(llm.embed([q], "query")[0], np.float32)
        v /= np.linalg.norm(v) + 1e-9
        s = self.chunk_vecs @ v
        idx = np.argsort(-s)[:k * 3]
        seen, out = set(), []
        for i in idx:
            d, p, t = self.chunks[i]
            if (d, p) in seen:
                continue
            seen.add((d, p))
            out.append(dict(doc_id=d, page=p, score=round(float(s[i]), 3), text=t[:400], title=self.docs.get(d, {}).get("title")))
            if len(out) >= k:
                break
        return out

    def ask(self, q, model=None):
        cfg = llm.load_config()
        model = model or cfg["models"]["ask"]
        sources = []
        try:
            for h in self.semantic(q, 10):
                sources.append(dict(doc_id=h["doc_id"], page=h["page"], text=h["text"], kind="passage"))
        except Exception:
            pass
        f = self.fts(q)
        if f:
            try:
                for r in self.repo.execute("""SELECT r.doc_id, r.page, r.quote, r.what, r.grade FROM rows_fts
                        JOIN rows r ON r.rowid=rows_fts.rowid WHERE rows_fts MATCH ? ORDER BY bm25(rows_fts) LIMIT 8""", (f,)):
                    sources.append(dict(doc_id=r["doc_id"], page=r["page"], kind="row",
                                        text=f'{r["what"]} [{GRADE_WORDS.get(r["grade"], r["grade"])}] Quote: "{r["quote"]}"'))
            except sqlite3.OperationalError:
                pass
        if not sources:
            return dict(answer="No passages matched. Is Ollama running for the search embeddings?", sources=[], model=model)
        block = "\n\n".join(f'[S{i + 1}] ({s["doc_id"]}, page {s["page"]}, "{self.docs.get(s["doc_id"], {}).get("title", "")}")\n{s["text"]}'
                            for i, s in enumerate(sources))
        prompt = f"""Answer the question using ONLY the sources below, which come from the USAID Files (documents posted by usaid.gov).
Cite every claim with its source tag like [S3]. If the sources do not answer the question, say so plainly. Do not use outside knowledge.
Grades in brackets say how firmly a document shows something: paid for, done, proposed, discussed. Never present a proposal as something that happened.

Question: {q}

Sources:
{block}"""
        t = time.time()
        answer = llm.chat(model, [{"role": "user", "content": prompt}], cfg, max_tokens=900)
        for i, s in enumerate(sources):
            s["tag"] = f"S{i + 1}"
            s["title"] = self.docs.get(s["doc_id"], {}).get("title")
        return dict(answer=answer, sources=sources, model=model, seconds=round(time.time() - t, 1))


STATE = None


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass

    def send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False, default=str).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if ctype.startswith("application/json") else "max-age=3600")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def file(self, path, ctype=None, inline=True):
        if not os.path.isfile(path):
            return self.send(404, {"error": "not found"})
        ctype = ctype or mimetypes.guess_type(path)[0] or "application/octet-stream"
        with open(path, "rb") as f:
            data = f.read()
        disp = "inline" if inline else f'attachment; filename="{os.path.basename(path)}"'
        self.send(200, data, ctype, {"Content-Disposition": disp})

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        try:
            u = urllib.parse.urlparse(self.path)
            p, qs = u.path, urllib.parse.parse_qs(u.query)
            g = lambda k, d="": qs.get(k, [d])[0]
            if p == "/" or p == "/index.html":
                return self.file(os.path.join(STATIC, "index.html"), "text/html; charset=utf-8")
            if p.startswith("/app/"):
                safe = os.path.normpath(os.path.join(STATIC, p[5:]))
                if safe.startswith(STATIC):
                    return self.file(safe)
            if p.startswith("/thumbs/"):
                name = os.path.basename(p)
                return self.file(os.path.join(ATLAS, "data", "thumbs", name), "image/png")
            if p.startswith("/file/"):
                did = urllib.parse.unquote(p[6:])
                d = STATE.docs.get(did)
                if not d or not d["file"]:
                    return self.send(404, {"error": "no file"})
                path = os.path.normpath(os.path.join(REPO, d["file"]))
                if not path.startswith(os.path.normpath(REPO)):
                    return self.send(403, {"error": "bad path"})
                return self.file(path, inline=path.lower().endswith(".pdf"))
            if p == "/api/bootstrap":
                return self.send(200, STATE.bootstrap())
            if p == "/api/merges/pending":
                return self.send(200, STATE.pending(int(g("limit", "500"))))
            if p.startswith("/api/doc/") and p.endswith("/text"):
                return self.send(200, STATE.doc_text(urllib.parse.unquote(p[9:-5])))
            if p.startswith("/api/doc/"):
                d = STATE.doc(urllib.parse.unquote(p[9:]))
                return self.send(200 if d else 404, d or {"error": "no such document"})
            if p.startswith("/api/entity/"):
                d = STATE.entity(int(p[12:]))
                return self.send(200 if d else 404, d or {"error": "no such entity"})
            if p.startswith("/api/thread/"):
                return self.send(200, STATE.thread(int(p[12:])))
            if p == "/api/search":
                return self.send(200, STATE.search(g("q"), g("semantic", "1") == "1"))
            if p == "/api/models":
                cfg = llm.load_config()
                return self.send(200, dict(models=llm.list_models(cfg), current=cfg["models"], embed=cfg["embed_model"],
                                           providers=llm.provider_status(cfg)))
            return self.send(404, {"error": "unknown path"})
        except Exception as e:
            traceback.print_exc()
            return self.send(500, {"error": str(e)})

    def do_POST(self):
        try:
            p, b = self.path, self.body()
            if p == "/api/merges/decide":
                for item in b.get("decisions", []):
                    STATE.decide(int(item["id"]), item["decision"])
                STATE.rebuild()
                return self.send(200, {"ok": True, "pending": STATE.pending_count()})
            if p == "/api/merges/manual":
                STATE.manual_merge(int(b["keep_id"]), int(b["merge_id"]))
                STATE.rebuild()
                return self.send(200, {"ok": True})
            if p == "/api/ask":
                return self.send(200, STATE.ask(b.get("q", ""), b.get("model")))
            if p == "/api/models":
                cfg = llm.load_config()
                for task in ("summary", "ask"):
                    if b.get(task):
                        cfg["models"][task] = b[task]
                llm.save_config(cfg)
                return self.send(200, cfg["models"])
            if p == "/api/providers":                   # BYOK: keys stay in local config.json only
                cfg = llm.load_config()
                for item in b.get("providers", []):
                    if item.get("name") in cfg["providers"] and cfg["providers"][item["name"]].get("byok"):
                        llm.set_provider(cfg, item["name"], item.get("api_key"), item.get("enabled"), item.get("clear", False))
                llm.save_config(cfg)
                return self.send(200, dict(providers=llm.provider_status(cfg)))
            if p == "/api/providers/test":
                ok, msg = llm.test_provider(b.get("name", ""))
                return self.send(200, dict(ok=ok, message=msg))
            return self.send(404, {"error": "unknown path"})
        except Exception as e:
            traceback.print_exc()
            return self.send(500, {"error": str(e)})


def main():
    global STATE
    t = time.time()
    STATE = State()
    print(f"Loaded {len(STATE.docs)} documents, {len(STATE.rows)} rows, {len(STATE.arcs)} map lines, "
          f"{len(STATE.chunks)} text chunks in {time.time() - t:.1f}s")
    print(f"Open  http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()


if __name__ == "__main__":
    main()
