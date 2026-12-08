"""
USAID Atlas - Stage 1 ingest (no LLM needed).

Reads every PDF / XLSX in the source folder and builds data/atlas.db:
  docs, pages (+ full-text index), messages (emails & chats), threads,
  entities (people / orgs / places), mentions, dates, places (lat/lon),
  merge_suggestions (for the first-run merge popups), and page-1 thumbnails.

Usage:
  python ingest.py --src "<folder of PDFs>" --out "<usaid-atlas>\\data"

(Legacy: the current pipeline is build\\build_layer.py over usaid-files-data. Kept for raw-PDF folders.)

Needs: pymupdf spacy rapidfuzz geonamescache python-dateutil openpyxl
       + spaCy model:  python -m spacy download en_core_web_md
       + Tesseract on PATH (only for scanned pages; skipped with a warning if missing)
"""
import argparse, json, os, re, shutil, sqlite3, subprocess, sys, tempfile
from collections import Counter, defaultdict
from datetime import datetime

import fitz  # pymupdf
from dateutil import parser as dparser

# ---------------------------------------------------------------- schema
SCHEMA = """
CREATE TABLE docs(id INTEGER PRIMARY KEY, filename TEXT, title TEXT, kind TEXT,
  pages INTEGER, doc_date TEXT, words INTEGER, ocr_pages INTEGER, thumb TEXT,
  summary TEXT);
CREATE TABLE pages(doc_id INTEGER, page INTEGER, text TEXT, ocr INTEGER,
  PRIMARY KEY(doc_id,page));
CREATE VIRTUAL TABLE pages_fts USING fts5(text, doc_id UNINDEXED, page UNINDEXED,
  tokenize='porter unicode61');
CREATE TABLE threads(id INTEGER PRIMARY KEY, subject TEXT, kind TEXT);
CREATE TABLE messages(id INTEGER PRIMARY KEY, doc_id INTEGER, page INTEGER,
  idx INTEGER, kind TEXT, sent TEXT, subject TEXT, thread_id INTEGER,
  from_raw TEXT, to_raw TEXT, cc_raw TEXT);
CREATE TABLE entities(id INTEGER PRIMARY KEY, name TEXT, type TEXT,
  canonical_id INTEGER, mentions INTEGER DEFAULT 0, docs INTEGER DEFAULT 0,
  emails TEXT, source TEXT);
CREATE TABLE mentions(entity_id INTEGER, doc_id INTEGER, page INTEGER, count INTEGER,
  PRIMARY KEY(entity_id,doc_id,page));
CREATE TABLE msg_people(message_id INTEGER, entity_id INTEGER, role TEXT);
CREATE TABLE dates(doc_id INTEGER, page INTEGER, iso TEXT, kind TEXT, text TEXT);
CREATE TABLE places(entity_id INTEGER PRIMARY KEY, lat REAL, lon REAL,
  country TEXT, place_kind TEXT, matched TEXT);
CREATE TABLE merge_suggestions(id INTEGER PRIMARY KEY, a_id INTEGER, b_id INTEGER,
  reason TEXT, score REAL, status TEXT DEFAULT 'pending');
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX ix_m_doc ON mentions(doc_id); CREATE INDEX ix_m_ent ON mentions(entity_id);
CREATE INDEX ix_msg_doc ON messages(doc_id); CREATE INDEX ix_mp_e ON msg_people(entity_id);
CREATE INDEX ix_dates ON dates(iso);
"""

# ------------------------------------------------------- domain knowledge
# email domain -> organization (redacted addresses still keep their domain)
DOMAIN_ORG = {
    "usaid.gov": "USAID", "state.gov": "U.S. Department of State",
    "fb.com": "Meta", "meta.com": "Meta", "facebook.com": "Meta",
    "google.com": "Google", "youtube.com": "YouTube", "jigsaw.google.com": "Jigsaw",
    "microsoft.com": "Microsoft", "twitter.com": "Twitter", "x.com": "Twitter",
    "nsc.eop.gov": "National Security Council", "who.eop.gov": "White House",
    "eop.gov": "Executive Office of the President", "internews.org": "Internews",
    "ifes.org": "IFES", "ned.org": "NED", "dai.com": "DAI",
    "disinformationindex.org": "Global Disinformation Index",
}
# seed alias groups -> suggested merges (shown in the merge popups, never auto-applied)
SEED_ALIASES = {
    "Meta": ["Facebook", "FB", "Meta Platforms", "Meta/FB", "Meta/Facebook", "Facebook/Meta", "Meta (Facebook)"],
    "YouTube": ["YT", "Youtube"],
    "Google": ["Alphabet", "Google LLC"],
    "USAID": ["U.S. Agency for International Development", "US Agency for International Development",
              "United States Agency for International Development", "the Agency", "AID"],
    "Samantha Power": ["Administrator Power", "Power", "A/AID", "Administrator Samantha Power", "Sam Power"],
    "Twitter": ["X Corp", "Twitter/X"],
    "U.S. Department of State": ["State Department", "State", "DOS", "the State Department"],
    "National Security Council": ["NSC"],
    "Global Disinformation Index": ["GDI"],
    "Nick Clegg": ["Clegg"],
    "Neal Mohan": ["Mohan"],
    "Susan Wojcicki": ["Wojcicki"],
}
# organization headquarters (place_kind='hq')
ORG_HQ = {
    "Meta": ("Menlo Park, CA", 37.4847, -122.1477), "Google": ("Mountain View, CA", 37.4220, -122.0841),
    "YouTube": ("San Bruno, CA", 37.6280, -122.4260), "Jigsaw": ("New York, NY", 40.7414, -74.0033),
    "Microsoft": ("Redmond, WA", 47.6423, -122.1391), "Twitter": ("San Francisco, CA", 37.7766, -122.4167),
    "USAID": ("Washington, DC", 38.8858, -77.0286), "U.S. Department of State": ("Washington, DC", 38.8943, -77.0484),
    "White House": ("Washington, DC", 38.8977, -77.0365), "National Security Council": ("Washington, DC", 38.8977, -77.0365),
}
PLACE_ALIASES = {
    "us": "United States", "u.s.": "United States", "usa": "United States", "u.s.a.": "United States",
    "america": "United States", "the united states": "United States", "uk": "United Kingdom",
    "u.k.": "United Kingdom", "britain": "United Kingdom", "dc": "Washington, D.C.",
    "d.c.": "Washington, D.C.", "washington dc": "Washington, D.C.", "washington, d.c.": "Washington, D.C.",
    "washington": "Washington, D.C.", "burma": "Myanmar", "drc": "Democratic Republic of the Congo",
    "the philippines": "Philippines", "ph": "Philippines", "the netherlands": "Netherlands",
    "silicon valley": "Silicon Valley", "menlo park": "Menlo Park", "davos": "Davos",
    "northern triangle": "Northern Triangle", "the northern triangle": "Northern Triangle",
    "the balkans": "Balkans", "sri lanka": "Sri Lanka", "cote d'ivoire": "Ivory Coast",
}
REGIONS = {  # regions/multi-country names used heavily in these files
    "Northern Triangle": (14.8, -88.5), "Balkans": (43.0, 20.5), "Silicon Valley": (37.39, -122.06),
    "Washington, D.C.": (38.9072, -77.0369), "Menlo Park": (37.4530, -122.1817), "Davos": (46.8027, 9.8360),
    "Sahel": (14.5, 0.0), "Middle East": (29.0, 41.0), "Central America": (13.5, -86.0),
    "Latin America": (-8.8, -55.5), "Eastern Europe": (50.0, 30.0), "Southeast Asia": (8.0, 110.0),
    "West Africa": (10.0, -3.0), "East Africa": (1.0, 38.0), "Europe": (50.0, 10.0), "Africa": (2.0, 21.0),
    "Asia": (30.0, 90.0), "Caucasus": (42.0, 44.0), "Central Asia": (45.0, 65.0),
}
JUNK = re.compile(r"^(\W+|\d[\d\W]*|b\)\(\d.*|\(b\).*|page \d+|re|fw|fwd|cc|ok|thanks?|hi|best)$", re.I)

# ---------------------------------------------------------------- helpers
def title_from_filename(fn):
    base = os.path.splitext(fn)[0]
    base = re.sub(r"-[0-9a-f]{12}$", "", base)
    return base.replace("-", " ").strip()

def norm_key(s):
    s = s.strip().strip(".,;:'\"()[]").replace("\u2019", "'")
    s = re.sub(r"^(the)\s+", "", s, flags=re.I)
    s = re.sub(r"'s$", "", s)
    return re.sub(r"\s+", " ", s).lower()

def clean_name(s):
    s = re.sub(r"\s+", " ", s).strip().strip(".,;:'\"()[]<>-")
    return s

def parse_dt(s, default=None):
    try:
        s = s.replace(" at ", " ")
        s = re.sub(r"(Eastern|Pacific|Central|Mountain) (Daylight|Standard) Time", "", s)
        d = dparser.parse(s, fuzzy=True, default=default)
        if 2005 <= d.year <= 2026:
            return d
    except Exception:
        pass
    return None

def norm_subject(s):
    s = s or ""
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"^\s*(re|fw|fwd|external|\[external\]|external:)\s*[:\-\]]?\s*", "", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s

ADDR = re.compile(r"([^<;,]*?)\s*<\s*([^>]*)>|([\w.\-+]+@[\w.\-]+)")
def parse_people(field):
    """'Amol Shalia <ashalia@usaid.gov>; Erma R. Hernandez <   @fb.com>' -> [(name,email,domain)]"""
    out = []
    for part in re.split(r";", field or ""):
        part = part.strip()
        if not part:
            continue
        m = re.search(r"(.*?)<\s*([^>]*)>", part)
        if m:
            name, em = clean_name(m.group(1)), m.group(2).strip()
        elif "@" in part:
            name, em = "", part
        else:
            name, em = clean_name(part), ""
        dom = em.split("@")[-1].lower().strip() if "@" in em else ""
        local = em.split("@")[0].strip() if "@" in em else ""
        email = em if local else ""
        out.append((name, email.lower(), dom))
    return out

# ------------------------------------------------------- message parsers
LABELS = ("From", "Sent", "Date", "To", "Cc", "CC", "Bcc", "Subject", "Attachments", "Importance")
def parse_emails(text):
    """Outlook/Gmail style header blocks: From: / Sent: / To: / Cc: / Subject:"""
    lines = text.splitlines()
    msgs = []
    for i, ln in enumerate(lines):
        if not re.match(r"^\s*From:\s*\S", ln):
            continue
        fields, cur = {}, None
        for ln2 in lines[i:i + 16]:
            m = re.match(r"^\s*(%s):\s*(.*)$" % "|".join(LABELS), ln2)
            if m:
                cur = m.group(1).capitalize()
                if cur == "Date":
                    cur = "Sent"
                fields[cur] = m.group(2).strip()
                if cur == "Subject":
                    break
            elif cur and ln2.strip() and cur in ("To", "Cc", "Bcc"):
                fields[cur] += " " + ln2.strip()
            elif cur and not ln2.strip() and "Subject" not in fields and len(fields) >= 2:
                continue
        if "Sent" in fields or "Subject" in fields:
            msgs.append(dict(kind="email", frm=fields.get("From", ""), to=fields.get("To", ""),
                             cc=fields.get("Cc", ""), sent=fields.get("Sent", ""),
                             subject=fields.get("Subject", ""), line=i))
    # "On Tue, Apr 19, 2022 at 5:25 PM Erma R. Hernandez <  @fb.com> wrote:"
    for m in re.finditer(r"On (.{8,45}?\d{4}),? (?:at )?([\d:]+\s*[AP]M),? (.{2,80}?)\s*wrote:", text, re.S):
        msgs.append(dict(kind="email", frm=re.sub(r"\s+", " ", m.group(3)), to="", cc="",
                         sent=m.group(1) + " " + m.group(2), subject="", line=text[:m.start()].count("\n")))
    return msgs

CHAT = re.compile(r"^\s*([\w.\-+]+@[\w.\-]+)\s+(.+?)\s{2,}(\w+day, \w+ \d{1,2}, \d{4} at [\d:]+ [AP]M[^\n]*)\n\s*To:\s*([^\n]+)", re.M)
def parse_chats(text):
    msgs = []
    for m in CHAT.finditer(text):
        msgs.append(dict(kind="chat", frm=f"{m.group(2).strip()} <{m.group(1)}>",
                         to=re.sub(r"([\w.\-+]+@[\w.\-]+)\s+(.+)", r"\2 <\1>", m.group(4).strip()),
                         cc="", sent=m.group(3), subject="", line=text[:m.start()].count("\n")))
    return msgs

# ------------------------------------------------------------- geocoding
class Geo:
    def __init__(self):
        import geonamescache
        gc = geonamescache.GeonamesCache()
        self.countries = {}
        for c in gc.get_countries().values():
            self.countries[c["name"].lower()] = c
        cents = COUNTRY_CENTROIDS
        self.cc_pos = cents
        self.cities = defaultdict(list)
        for c in gc.get_cities().values():
            self.cities[c["name"].lower()].append(c)
            for alt in (c.get("alternatenames") or [])[:0]:
                pass
        self.states = {s["name"].lower(): s for s in gc.get_us_states().values()}

    def lookup(self, name):
        k = name.strip().lower()
        k = PLACE_ALIASES.get(k, name).lower() if k in PLACE_ALIASES else k
        canon = PLACE_ALIASES.get(name.strip().lower(), name.strip())
        if canon in REGIONS:
            lat, lon = REGIONS[canon]
            return dict(lat=lat, lon=lon, country="", place_kind="region" if canon not in
                        ("Washington, D.C.", "Menlo Park", "Davos") else "city", matched=canon)
        if k in self.countries:
            c = self.countries[k]
            pos = self.cc_pos.get(c["iso"])
            if pos:
                return dict(lat=pos[0], lon=pos[1], country=c["iso"], place_kind="country", matched=c["name"])
        if k in self.cities:
            c = max(self.cities[k], key=lambda x: x.get("population", 0))
            if c.get("population", 0) >= 50000:
                return dict(lat=c["latitude"], lon=c["longitude"], country=c["countrycode"],
                            place_kind="city", matched=c["name"])
        return None

# approximate country centroids (ISO2 -> lat, lon); geonamescache has no country coordinates
COUNTRY_CENTROIDS = json.loads(open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                 "country_centroids.json"), encoding="utf-8").read())

# ------------------------------------------------------------------- OCR
def ocr_page(page):
    if not shutil.which("tesseract"):
        return ""
    pix = page.get_pixmap(dpi=220)
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "p.png")
        pix.save(p)
        r = subprocess.run(["tesseract", p, "stdout", "--psm", "3"], capture_output=True, text=True)
        return r.stdout

# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    os.makedirs(os.path.join(a.out, "thumbs"), exist_ok=True)
    tmpdb = os.path.join(tempfile.gettempdir(), "atlas_build.db")
    if os.path.exists(tmpdb):
        os.remove(tmpdb)
    db = sqlite3.connect(tmpdb)
    db.executescript(SCHEMA)

    import spacy
    nlp = spacy.load("en_core_web_md", disable=["lemmatizer"])
    nlp.max_length = 3_000_000
    geo = Geo()

    files = sorted(f for f in os.listdir(a.src) if f.lower().endswith((".pdf", ".xlsx")))
    if a.limit:
        files = files[:a.limit]

    ent_ids = {}                       # (normkey,type) -> id
    ent_names = defaultdict(Counter)   # id -> surface forms
    ent_emails = defaultdict(set)
    ent_source = {}
    mention_ct = Counter()             # (eid,doc,page) -> n

    def ent(name, typ, source="ner"):
        name = clean_name(name)
        if len(name) < 2 or JUNK.match(name) or "@" in name or len(name) > 80:
            return None
        key = (norm_key(name), typ)
        if key not in ent_ids:
            ent_ids[key] = len(ent_ids) + 1
            ent_source[ent_ids[key]] = source
        eid = ent_ids[key]
        ent_names[eid][name] += 1
        if source == "header":
            ent_source[eid] = "header"
        return eid

    thread_ids = {}
    msg_id = 0
    total_ocr = 0

    for di, fn in enumerate(files, 1):
        path = os.path.join(a.src, fn)
        title = title_from_filename(fn)
        page_texts, ocr_flags = [], []
        thumb = ""
        if fn.lower().endswith(".pdf"):
            kind = "doc"
            pdf = fitz.open(path)
            for pg in pdf:
                t = pg.get_text("text")
                o = 0
                if len(t.strip()) < 25:
                    t2 = ocr_page(pg)
                    if len(t2.strip()) > len(t.strip()):
                        t, o = t2, 1
                page_texts.append(t)
                ocr_flags.append(o)
            if len(pdf):
                pix = pdf[0].get_pixmap(matrix=fitz.Matrix(0.6, 0.6))
                thumb = f"thumbs/{di}.png"
                pix.save(os.path.join(a.out, thumb))
            pdf.close()
        else:
            kind = "sheet"
            import openpyxl
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            for ws in wb.worksheets:
                rows = []
                for r in ws.iter_rows(values_only=True):
                    vals = [str(v) for v in r if v not in (None, "")]
                    if vals:
                        rows.append(" | ".join(vals))
                page_texts.append(f"[Sheet: {ws.title}]\n" + "\n".join(rows))
                ocr_flags.append(0)
        total_ocr += sum(ocr_flags)
        full = "\n".join(page_texts)

        # ---- messages
        msgs = []
        for pno, t in enumerate(page_texts, 1):
            for m in (parse_chats(t) if fn.startswith("chatlog") else parse_emails(t)):
                m["page"] = pno
                msgs.append(m)
        if fn.startswith("chatlog"):
            kind = "chat"
        elif sum(1 for m in msgs if m["kind"] == "email") >= 1 and kind == "doc":
            kind = "email"

        doc_dates = []
        last_subject = ""
        for idx, m in enumerate(msgs):
            msg_id += 1
            d = parse_dt(m["sent"]) if m["sent"] else None
            subj = m["subject"] or last_subject or (title if kind == "email" else "")
            if m["subject"]:
                last_subject = m["subject"]
            if kind == "chat":
                parts = sorted({p[1] or p[0] for p in parse_people(m["frm"]) + parse_people(m["to"])})
                tkey, tsubj = ("chat", tuple(parts)), "Chat: " + ", ".join(parts)
            else:
                tkey, tsubj = ("email", norm_subject(subj)), subj
            if tkey not in thread_ids:
                thread_ids[tkey] = len(thread_ids) + 1
                db.execute("INSERT INTO threads VALUES(?,?,?)", (thread_ids[tkey], tsubj, tkey[0]))
            iso = d.isoformat() if d else None
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (msg_id, di, m["page"], idx, m["kind"], iso, subj, thread_ids[tkey],
                        m["frm"], m["to"], m["cc"]))
            if d:
                doc_dates.append(d)
                db.execute("INSERT INTO dates VALUES(?,?,?,?,?)", (di, m["page"], d.date().isoformat(), "written", m["sent"]))
            for role, field in (("from", m["frm"]), ("to", m["to"]), ("cc", m["cc"])):
                for name, email, dom in parse_people(field):
                    if name and not re.search(r"@|scheduling|admin$", name, re.I):
                        eid = ent(name, "PERSON", "header")
                        if eid:
                            if email:
                                ent_emails[eid].add(email)
                            db.execute("INSERT INTO msg_people VALUES(?,?,?)", (msg_id, eid, role))
                            mention_ct[(eid, di, m["page"])] += 1
                    if dom:
                        org = DOMAIN_ORG.get(dom) or (dom if "." in dom else None)
                        if org:
                            oid = ent(org, "ORG", "header")
                            if oid:
                                db.execute("INSERT INTO msg_people VALUES(?,?,?)", (msg_id, oid, role + "_org"))
                                mention_ct[(oid, di, m["page"])] += 1

        # ---- NER per page
        for pno, t in enumerate(page_texts, 1):
            db.execute("INSERT INTO pages VALUES(?,?,?,?)", (di, pno, t, ocr_flags[pno - 1]))
            db.execute("INSERT INTO pages_fts(text,doc_id,page) VALUES(?,?,?)", (t, di, pno))
            tt = re.sub(r"[ \t]+", " ", t)
            doc = nlp(tt[:900_000])
            for e in doc.ents:
                lab = {"PERSON": "PERSON", "ORG": "ORG", "GPE": "PLACE", "LOC": "PLACE",
                       "FAC": "PLACE", "DATE": "DATE"}.get(e.label_)
                if not lab:
                    continue
                txt = e.text.replace("\n", " ")
                if lab == "DATE":
                    if re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d{1,2}|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d\d-\d\d", txt, re.I):
                        base = doc_dates[0] if doc_dates else datetime(2022, 1, 1)
                        d = parse_dt(txt, default=base.replace(day=1) if base else None)
                        if d:
                            db.execute("INSERT INTO dates VALUES(?,?,?,?,?)", (di, pno, d.date().isoformat(), "mentioned", txt[:80]))
                    continue
                eid = ent(txt, lab)
                if eid:
                    mention_ct[(eid, di, pno)] += 1

        # ---- doc date: messages > filename > mentioned
        dd = min(doc_dates).date().isoformat() if doc_dates else None
        if not dd:
            m = re.search(r"(20[12]\d)[-]?(\d\d)[-]?(\d\d)", fn)
            if m and 1 <= int(m.group(2)) <= 12:
                dd = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        if not dd:
            r = db.execute("SELECT iso FROM dates WHERE doc_id=? ORDER BY iso LIMIT 1", (di,)).fetchone()
            dd = r[0] if r else None
        words = len(full.split())
        db.execute("INSERT INTO docs VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                   (di, fn, title, kind, len(page_texts), dd, words, sum(ocr_flags), thumb))
        print(f"[{di}/{len(files)}] {kind:5} p={len(page_texts):3} w={words:6} msgs={len(msgs):3} ocr={sum(ocr_flags)} {title[:60]}", flush=True)
        db.commit()

    # ---- entities
    for (k, typ), eid in ent_ids.items():
        name = ent_names[eid].most_common(1)[0][0]
        db.execute("INSERT INTO entities(id,name,type,canonical_id,emails,source) VALUES(?,?,?,?,?,?)",
                   (eid, name, typ, eid, json.dumps(sorted(ent_emails[eid])), ent_source[eid]))
    for (eid, di, pno), n in mention_ct.items():
        db.execute("INSERT INTO mentions VALUES(?,?,?,?)", (eid, di, pno, n))
    db.execute("""UPDATE entities SET mentions=(SELECT SUM(count) FROM mentions m WHERE m.entity_id=entities.id),
                  docs=(SELECT COUNT(DISTINCT doc_id) FROM mentions m WHERE m.entity_id=entities.id)""")

    # people misfiled as ORG/PLACE by spaCy but known from headers: suggest, don't touch
    # ---- places
    for eid, name, typ in db.execute("SELECT id,name,type FROM entities WHERE type IN ('PLACE','ORG')").fetchall():
        if typ == "PLACE":
            g = geo.lookup(name)
            if g:
                db.execute("INSERT INTO places VALUES(?,?,?,?,?,?)", (eid, g["lat"], g["lon"], g["country"], g["place_kind"], g["matched"]))
        elif name in ORG_HQ:
            lbl, lat, lon = ORG_HQ[name]
            db.execute("INSERT INTO places VALUES(?,?,?,?,?,?)", (eid, lat, lon, "US", "hq", lbl))

    build_merge_suggestions(db)

    db.execute("INSERT INTO meta VALUES('built',?)", (datetime.now().isoformat(timespec="seconds"),))
    db.execute("INSERT INTO meta VALUES('ocr_pages',?)", (str(total_ocr),))
    db.commit()
    db.execute("VACUUM")
    db.close()
    shutil.copyfile(tmpdb, os.path.join(a.out, "atlas.db"))
    print("done ->", os.path.join(a.out, "atlas.db"))


def build_merge_suggestions(db):
    from rapidfuzz import fuzz
    rows = db.execute("SELECT id,name,type,mentions,emails,source FROM entities WHERE mentions>0").fetchall()
    by_key = {(norm_key(n), t): (i, n) for i, n, t, *_ in rows}
    seen = set()

    def add(a, b, reason, score):
        if a == b:
            return
        k = tuple(sorted((a, b)))
        if k in seen:
            return
        seen.add(k)
        db.execute("INSERT INTO merge_suggestions(a_id,b_id,reason,score) VALUES(?,?,?,?)", (a, b, reason, score))

    # 1. seed aliases (any type: spaCy often tags 'FB' as PERSON/PLACE)
    for canon, aliases in SEED_ALIASES.items():
        targets = [(i, n) for (k, t), (i, n) in by_key.items() if k == norm_key(canon)]
        if not targets:
            continue
        tgt = targets[0][0]
        for al in aliases:
            for (k, t), (i, n) in by_key.items():
                if k == norm_key(al):
                    add(tgt, i, f"known alias of {canon}", 0.95)
        for (k, t), (i, n) in by_key.items():   # same name, different type
            if k == norm_key(canon) and i != tgt:
                add(tgt, i, "same name, different type", 0.9)

    people = [(i, n, m) for i, n, t, m, *_ in rows if t == "PERSON"]
    full = [(i, n, m) for i, n, m in people if len(n.split()) >= 2]
    # 2. surname-only / first+last vs first+middle+last
    last_index = defaultdict(list)
    for i, n, m in full:
        last_index[n.split()[-1].lower()].append((i, n, m))
    for i, n, m in people:
        toks = n.split()
        if len(toks) == 1:
            cands = last_index.get(toks[0].lower(), [])
            if len(cands) == 1:
                add(cands[0][0], i, f"surname matches {cands[0][1]}", 0.7)
        elif len(toks) >= 3:
            short = f"{toks[0]} {toks[-1]}"
            if (norm_key(short), "PERSON") in by_key:
                add(by_key[(norm_key(short), "PERSON")][0], i, "middle name/initial variant", 0.9)
    # 3. fuzzy spelling within type (people & orgs with >=2 mentions)
    for typ in ("PERSON", "ORG"):
        pool = sorted([(i, n, m) for i, n, t, m, *_ in rows if t == typ and m >= 2], key=lambda x: -x[2])[:1500]
        for x in range(len(pool)):
            for y in range(x + 1, len(pool)):
                a, b = pool[x], pool[y]
                if abs(len(a[1]) - len(b[1])) > 6 or a[1][0].lower() != b[1][0].lower():
                    continue
                s = fuzz.ratio(a[1].lower(), b[1].lower())
                if s >= 90:
                    add(a[0], b[0], f"similar spelling ({int(s)}%)", s / 100)
    # 4. email local-part ties a header person to NER variants (e.g. vzakem -> Zakem)
    for i, n, t, m, emails, src in rows:
        if t != "PERSON":
            continue
        for em in json.loads(emails or "[]"):
            local = em.split("@")[0]
            for j, n2, m2 in people:
                if j != i and len(n2.split()) == 1 and len(n2) > 3 and local.endswith(n2.lower()):
                    add(i, j, f"email {em} matches surname", 0.75)


if __name__ == "__main__":
    main()
