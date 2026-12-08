r"""
USAID Atlas - build the layer that sits on top of usaid-files-data.

Reads (never modifies):  usaid-files-data/usaid_files.sqlite  + originals/
Writes:                  usaid-atlas/data/atlas.db  + data/thumbs/*.png

atlas.db holds: docs, messages, threads, entities (people / orgs / USAID units /
places / groups), links (entity <-> row / doc / message), places (lat/lon),
dates (written vs event), merge_suggestions, merges.
The repo's own tables (rows, pages, full-text search) are read by the app
directly from usaid_files.sqlite, so nothing is duplicated.

Run (PowerShell):
  .\.venv\Scripts\python.exe build\build_layer.py
"""
import json, os, re, sqlite3, sys, warnings
warnings.filterwarnings("ignore")
from collections import Counter, defaultdict
from datetime import datetime

from dateutil import parser as dparser

HERE = os.path.dirname(os.path.abspath(__file__))
ATLAS = os.path.dirname(HERE)
REPO = os.path.join(os.path.dirname(ATLAS), "usaid-files-data")
SRC_DB = os.path.join(REPO, "usaid_files.sqlite")
OUT = os.path.join(ATLAS, "data")
OUT_DB = os.path.join(OUT, "atlas.db")

SCHEMA = """
CREATE TABLE docs(id TEXT PRIMARY KEY, batch INT, title TEXT, type TEXT, pages INT,
  rows INT, doc_date TEXT, date_source TEXT, file TEXT, thumb TEXT, summary TEXT, about TEXT);
CREATE TABLE threads(id INTEGER PRIMARY KEY, subject TEXT, kind TEXT);
CREATE TABLE messages(id INTEGER PRIMARY KEY, doc_id TEXT, page INT, kind TEXT,
  sent TEXT, subject TEXT, thread_id INT, from_raw TEXT, to_raw TEXT, cc_raw TEXT);
CREATE TABLE entities(id INTEGER PRIMARY KEY, name TEXT, type TEXT, category TEXT,
  emails TEXT, n_rows INT DEFAULT 0, n_docs INT DEFAULT 0, n_msgs INT DEFAULT 0);
-- kind: counterpart | unit | place | from | to | cc | from_org | to_org | cc_org
CREATE TABLE links(entity_id INT, kind TEXT, row_uid TEXT, doc_id TEXT, page INT, message_id INT);
CREATE TABLE places(entity_id INTEGER PRIMARY KEY, lat REAL, lon REAL, iso TEXT,
  place_kind TEXT, matched TEXT);
CREATE TABLE unplaced(entity_id INTEGER PRIMARY KEY, reason TEXT);
CREATE TABLE dates(iso TEXT, kind TEXT, certainty TEXT, doc_id TEXT, page INT,
  row_uid TEXT, message_id INT, text TEXT);
CREATE TABLE merge_suggestions(id INTEGER PRIMARY KEY, keep_id INT, merge_id INT,
  reason TEXT, score REAL, status TEXT DEFAULT 'pending');
CREATE TABLE merges(merge_id INTEGER PRIMARY KEY, into_id INT, decided TEXT);
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX ix_l_e ON links(entity_id); CREATE INDEX ix_l_d ON links(doc_id);
CREATE INDEX ix_l_r ON links(row_uid); CREATE INDEX ix_dates ON dates(iso);
CREATE INDEX ix_msg_t ON messages(thread_id);
"""

# ------------------------------------------------------------ knowledge
DOMAIN_ORG = {
    "usaid.gov": "USAID", "state.gov": "State Department", "fb.com": "Meta", "meta.com": "Meta",
    "facebook.com": "Meta", "google.com": "Google", "youtube.com": "YouTube", "jigsaw.google.com": "Jigsaw",
    "microsoft.com": "Microsoft", "twitter.com": "Twitter", "nsc.eop.gov": "National Security Council",
    "who.eop.gov": "White House", "omb.eop.gov": "OMB", "internews.org": "Internews", "irex.org": "IREX",
    "norc.org": "NORC", "ifes.org": "IFES", "ned.org": "NED", "dai.com": "DAI", "chemonics.com": "Chemonics",
    "disinformationindex.org": "Global Disinformation Index", "bbc.co.uk": "BBC Media Action",
}
GENERIC_DOMAINS = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "aol.com", "icloud.com"}

SEED_ALIASES = {  # canonical: aliases   (suggestions only - you approve them)
    "Meta": ["Facebook", "FB", "Meta Platforms", "Meta/Facebook", "Facebook/Meta", "Meta (Facebook)", "Instagram/Meta"],
    "YouTube": ["YT", "Youtube"],
    "Google": ["Alphabet", "Google/YouTube"],
    "State Department": ["State", "DOS", "U.S. Department of State", "Department of State", "the State Department", "DoS"],
    "National Security Council": ["NSC", "the NSC"],
    "Global Engagement Center": ["GEC", "State/GEC", "State GEC"],
    "NORC": ["NORC at the University of Chicago", "NORC, University of Chicago"],
    "Department of Defense": ["DOD", "DoD"],
    "Global Disinformation Index": ["GDI"],
    "USAID": ["U.S. Agency for International Development", "USAID/Washington", "the Agency"],
    "Samantha Power": ["Administrator Power", "Administrator Samantha Power", "A/AID", "the Administrator"],
    "Twitter": ["X", "Twitter/X"],
    "European Union": ["EU"],
    "Freedom Online Coalition": ["FOC"],
}

PLACE_ALIASES = {
    "bih": "Bosnia and Herzegovina", "bosnia": "Bosnia and Herzegovina", "bosnia-herzegovina": "Bosnia and Herzegovina",
    "burma": "Myanmar", "by": "Belarus", "ukr": "Ukraine", "drc": "Democratic Republic of the Congo",
    "democratic republic of congo": "Democratic Republic of the Congo", "dr congo": "Democratic Republic of the Congo",
    "rok": "South Korea", "korea": "South Korea", "the gambia": "Gambia", "the philippines": "Philippines",
    "macedonia": "North Macedonia", "northern macedonia": "North Macedonia", "kyrgyz republic": "Kyrgyzstan",
    "cote d'ivoire": "Ivory Coast", "côte d'ivoire": "Ivory Coast", "people's republic of china (prc)": "China",
    "prc": "China", "uk": "United Kingdom", "us": "United States", "u.s.": "United States", "usa": "United States",
    "czech republic": "Czechia", "west bank & gaza": "Palestinian Territory", "west bank and gaza": "Palestinian Territory",
    "kosovo": "Kosovo", "dc": "Washington, D.C.", "washington": "Washington, D.C.",
}
REGIONS = {  # name -> (lat, lon) ; drawn as regional halos, not country pins
    "Africa": (2, 21), "sub-Saharan Africa": (-5, 22), "East Africa": (1, 38), "West Africa": (11, -3),
    "Coastal West Africa": (7, -1), "Sahel": (15, 2), "Asia": (30, 95), "Southeast Asia": (8, 110), "SE Asia": (8, 110),
    "SEA": (8, 110), "Asia Pacific": (5, 125), "Asia and the Pacific": (5, 125), "Indo-Pacific region": (0, 120),
    "Regional Asia": (15, 100), "Asia region": (15, 100), "Regional Development Mission for Asia": (13.75, 100.5),
    "Association of Southeast Asian Nations (ASEAN)": (8, 110), "Central Asia": (43, 65), "Central Asia Republics": (43, 65),
    "Central Asian Republics": (43, 65), "Middle East": (29, 42), "ME": (29, 42), "MENA": (27, 25),
    "Middle East and North Africa": (27, 25), "Middle East and North Africa (MENA)": (27, 25), "Middle East Mission": (29, 42),
    "Europe": (50, 10), "Central Europe": (49, 17), "Eastern Europe": (50, 28), "Central and Eastern Europe": (49, 22),
    "Europe and Eurasia": (48, 35), "Europe/Eurasia": (48, 35), "Eurasia": (48, 55), "E&E": (48, 35), "EE": (48, 35),
    "Eastern Partnership": (46, 33), "Eurasia Non Presence (ENP)": (48, 55), "Balkans": (43, 20.5),
    "Western Balkans": (43, 19.5), "West Balkans": (43, 19.5), "Caucasus": (42, 44.5), "Americas": (15, -80),
    "LAC": (5, -70), "LAC Region": (5, -70), "LAC Regional": (5, -70), "Latin America": (-5, -60),
    "Latin America and the Caribbean": (5, -70), "Central America": (13.5, -86), "Northern Triangle": (14.8, -88.5),
    "Caribbean": (18, -72), "Eastern and Southern Caribbean": (14, -61.5), "South America": (-15, -60),
    "Donbas": (48.0, 38.0), "Crimea": (45.3, 34.4), "Nagorno-Karabakh": (39.8, 46.75), "Darien gap": (8.0, -77.5),
    "BARMM": (7.2, 124.2), "Hong Kong": (22.32, 114.17), "Washington, D.C.": (38.9072, -77.0369),
    "Kosovo": (42.6, 20.9), "Misrata, Libya": (32.375, 15.092),
}
NON_GEO = re.compile(r"countries|global|partner|worldwide|developing|income|nato|presence|spcps|^dr$|^ngcas$|asia ee lac", re.I)

ORG_HQ = {
    "Meta": ("Menlo Park, CA", 37.4847, -122.1477), "Google": ("Mountain View, CA", 37.4220, -122.0841),
    "YouTube": ("San Bruno, CA", 37.6280, -122.4260), "Jigsaw": ("New York, NY", 40.7414, -74.0033),
    "Microsoft": ("Redmond, WA", 47.6423, -122.1391), "Twitter": ("San Francisco, CA", 37.7766, -122.4167),
    "TikTok": ("Culver City, CA", 34.0211, -118.3965), "USAID": ("Washington, DC", 38.8858, -77.0286),
    "State Department": ("Washington, DC", 38.8943, -77.0484), "National Security Council": ("Washington, DC", 38.8977, -77.0365),
    "White House": ("Washington, DC", 38.8977, -77.0365), "Internews": ("Arcata, CA", 40.8665, -124.0828),
    "IREX": ("Washington, DC", 38.9055, -77.0410), "NORC": ("Chicago, IL", 41.7886, -87.5987),
    "BBC Media Action": ("London", 51.5186, -0.1438), "Zinc Network": ("London", 51.5072, -0.1276),
}

# ------------------------------------------------------------- helpers
def norm_key(s):
    s = s.replace("’", "'").strip().strip(".,;:'\"()[]")
    s = re.sub(r"^the\s+", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).lower()

def clean(s):
    s = re.sub(r"\s+", " ", s or "").strip().strip(".,;:'\"[]<>-").strip()
    while s.endswith(")") and s.count("(") < s.count(")"):
        s = s[:-1].strip()
    while s.startswith("(") and s.count("(") > s.count(")"):
        s = s[1:].strip()
    return s

def parse_dt(s, default=None):
    if not s:
        return None
    try:
        s2 = re.sub(r"\bat\b", " ", s)
        s2 = re.sub(r"(Eastern|Pacific|Central|Mountain|Coordinated Universal) ?(Daylight|Standard)? Time|GMT[+\-]?\d*|UTC", "", s2)
        d = dparser.parse(s2, fuzzy=True, default=default or datetime(2022, 1, 1))
        return d if 2005 <= d.year <= 2026 else None
    except Exception:
        return None

def norm_subject(s):
    s, prev = s or "", None
    while prev != s:
        prev = s
        s = re.sub(r"^\s*(re|fw|fwd|external|\[external\])\s*[:\]_\-]+\s*", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip().lower()

def parse_people(field):
    """Outlook 'Name <a@b>; Name <@fb.com>'  or Vault 'a@b Name, c@d Name' -> [(name, email, domain)]"""
    out = []
    field = field or ""
    if re.search(r"[\w.\-+]+@[\w.\-]+\s+[A-Z]", field) and "<" not in field:      # Vault style
        for m in re.finditer(r"([\w.\-+\[\]]+@[\w.\-]+)\s+([^,@]+?)(?=,[\s,]*[\w.\-+\[\]]+@|$)", field):
            em = m.group(1).lower()
            out.append((clean(m.group(2)), em if real_email(em) else "", em.split("@")[1]))
        return out
    for part in re.split(r";", field):
        part = part.strip()
        if not part:
            continue
        m = re.search(r"(.*?)<\s*([^>]*)>", part)
        if m:
            name, em = clean(m.group(1)), m.group(2).strip().lower()
        elif "@" in part:
            name, em = "", part.lower()
        else:
            name, em = clean(part), ""
        dom = em.split("@")[-1].strip() if "@" in em else ""
        email = em if real_email(em) else ""
        out.append((name, email, dom))
    return out

def real_email(em):
    local = em.split("@")[0].strip() if "@" in em else ""
    return bool(local) and not re.search(r"redact|withheld|\[|\(b\)", local, re.I)

LABELS = ("From", "Sent", "Date", "To", "Cc", "CC", "Bcc", "Subject")
def parse_outlook(text):
    lines, msgs = text.splitlines(), []
    for i, ln in enumerate(lines):
        if not re.match(r"^\s*From:\s*\S", ln):
            continue
        f, cur = {}, None
        for ln2 in lines[i:i + 14]:
            m = re.match(r"^\s*(%s):\s*(.*)$" % "|".join(LABELS), ln2)
            if m:
                cur = {"Date": "Sent", "CC": "Cc"}.get(m.group(1), m.group(1))
                f[cur] = m.group(2).strip()
                if cur == "Subject":
                    break
            elif cur in ("To", "Cc", "Bcc") and ln2.strip():
                f[cur] += " " + ln2.strip()
        if "Sent" in f:
            msgs.append(dict(frm=f.get("From", ""), to=f.get("To", ""), cc=f.get("Cc", ""),
                             sent=f["Sent"], subject=f.get("Subject", "")))
    return msgs

VAULT = re.compile(r"^\s*([\w.\-+]+@[\w.\-]+)\s+(.+?)\s{2,}(\w+day, \w+ \d{1,2}, \d{4} at [\d:]+ ?[AP]M[^\n]*)", re.M)
def parse_vault(text, first_subject):
    """Google Vault export: 'a@b Name    Monday, June 20, 2022 at 9:04:01 PM EDT' then To:/Cc: lines"""
    msgs = []
    for m in VAULT.finditer(text):
        tail = text[m.end():m.end() + 2500].splitlines()[1:]
        block, started = [], False
        for ln in tail:                      # header lines run until the first blank line
            if not ln.strip():
                if started:
                    break
                continue
            if not started and not re.match(r"^\s*(To|Cc|Bcc):", ln):
                break
            started = True
            block.append(ln.strip())
        joined = " ".join(block)
        to = cc = ""
        mt = re.search(r"To:\s*(.*?)(?=\s(?:Cc|Bcc):|$)", joined)
        mc = re.search(r"Cc:\s*(.*?)(?=\sBcc:|$)", joined)
        to = mt.group(1) if mt else ""
        cc = mc.group(1) if mc else ""
        msgs.append(dict(frm=f"{clean(m.group(2))} <{m.group(1)}>", to=to, cc=cc, sent=m.group(3), subject=first_subject))
    return msgs

def is_person_name(n):
    if not n or "@" in n or len(n) > 60 or len(n) < 3:
        return False
    if re.search(r"redacted|withheld|\(b\)", n, re.I):
        return False
    if re.search(r"\b(team|troika|scheduling|admin|calendar|group|office|staff|list|bureau|info|noreply|desk)\b", n, re.I):
        return False
    return bool(re.match(r"^[A-Z][\w'\-.]*(\s+[A-Z][\w'\-.]*){0,4}$", n))

def acronym(n):
    w = [x for x in re.findall(r"[A-Za-z]+", n) if x.lower() not in ("of", "the", "and", "for", "at", "on", "in")]
    return "".join(x[0] for x in w).upper() if len(w) >= 2 else ""

# --------------------------------------------------------------- build
def main():
    if not os.path.exists(SRC_DB):
        sys.exit(f"Can't find {SRC_DB}")
    os.makedirs(os.path.join(OUT, "thumbs"), exist_ok=True)
    tmp = OUT_DB + ".building"
    if os.path.exists(tmp):
        os.remove(tmp)
    src = sqlite3.connect(f"file:{SRC_DB}?mode=ro", uri=True)
    db = sqlite3.connect(tmp)
    db.executescript(SCHEMA)
    centroids = json.load(open(os.path.join(HERE, "country_centroids.json"), encoding="utf-8"))
    import geonamescache
    gc = geonamescache.GeonamesCache()
    countries = {c["name"].lower(): c["iso"] for c in gc.get_countries().values()}
    cities = defaultdict(list)
    for c in gc.get_cities().values():
        cities[c["name"].lower()].append(c)

    ents = {}          # (normkey, type) -> id
    names = defaultdict(Counter)
    cats = defaultdict(Counter)
    emails = defaultdict(set)

    def ent(name, typ, cat=""):
        name = clean(name)
        if len(name) < 2:
            return None
        if typ in ("ORG", "PERSON") and name[:1].islower():
            typ = "GROUP"                                  # 'social media companies', 'think tanks'
        k = (norm_key(name), typ)
        if k not in ents:
            ents[k] = len(ents) + 1
        i = ents[k]
        names[i][name] += 1
        if cat:
            cats[i][cat] += 1
        return i

    def link(eid, kind, row_uid=None, doc_id=None, page=None, message_id=None):
        if eid:
            db.execute("INSERT INTO links VALUES(?,?,?,?,?,?)", (eid, kind, row_uid, doc_id, page, message_id))

    # ---- documents
    docs = src.execute("""SELECT id,batch,title_on_usaid_gov,type_on_usaid_gov,pages,rows,
                          file_in_this_repository,filename FROM documents ORDER BY id""").fetchall()
    pages = defaultdict(list)
    for d, p, t in src.execute("SELECT doc_id,page,text FROM pages ORDER BY doc_id,page"):
        pages[d].append((p, t or ""))

    # ---- messages & threads
    thread_ids, msg_id, doc_dates = {}, 0, defaultdict(list)
    for did, batch, title, typ, npages, nrows, file, fname in docs:
        if typ not in ("Email", "Chat log"):
            continue
        first_subject = (pages[did][0][1].splitlines() or [""])[0].strip() if pages[did] else title
        for pno, text in pages[did]:
            found = parse_vault(text, first_subject) if VAULT.search(text) else parse_outlook(text)
            for m in found:
                d = parse_dt(m["sent"])
                subj = m["subject"] or first_subject or title
                if typ == "Chat log":
                    who = sorted({(e or n) for n, e, _ in parse_people(m["frm"]) + parse_people(m["to"])})
                    key, tsubj = ("chat", tuple(who)), "Chat: " + ", ".join(who)
                else:
                    key, tsubj = ("email", norm_subject(subj)), clean(subj)
                if key not in thread_ids:
                    thread_ids[key] = len(thread_ids) + 1
                    db.execute("INSERT INTO threads VALUES(?,?,?)", (thread_ids[key], tsubj, key[0]))
                msg_id += 1
                iso = d.isoformat(timespec="minutes") if d else None
                db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (msg_id, did, pno, "chat" if typ == "Chat log" else "email", iso, subj,
                            thread_ids[key], m["frm"], m["to"], m["cc"]))
                if d:
                    doc_dates[did].append(d)
                    db.execute("INSERT INTO dates VALUES(?,?,?,?,?,?,?,?)",
                               (d.date().isoformat(), "written", "exact", did, pno, None, msg_id, m["sent"][:60]))
                for role, field in (("from", m["frm"]), ("to", m["to"]), ("cc", m["cc"])):
                    for n, em, dom in parse_people(field):
                        if is_person_name(n):
                            pid = ent(n, "PERSON")
                            if em:
                                emails[pid].add(em)
                            link(pid, role, doc_id=did, page=pno, message_id=msg_id)
                        if dom and dom not in GENERIC_DOMAINS:
                            org = DOMAIN_ORG.get(dom, dom)
                            link(ent(org, "ORG"), role + "_org", doc_id=did, page=pno, message_id=msg_id)

    # ---- rows: counterparts, USAID units, places, event dates
    rows = src.execute("SELECT uid,doc_id,page,counterpart,counterpart_type,usaid_unit,period_printed FROM rows").fetchall()
    for uid, did, page, cp, cpt, unit, period in rows:
        parts = [p for p in re.split(r";", cp or "") if p.strip()]
        out = []
        for p in parts:
            if "," in p and re.search(r",\s*(and\s+)?[A-Z]", p) and not re.search(r"University", p):
                out += [x for x in re.split(r",\s*(?:and\s+)?|\s+and\s+(?=[A-Z])", p) if x.strip()]
            else:
                out.append(p)
        for p in out:
            if "withheld" in p.lower():
                continue
            link(ent(p, "ORG", cpt or ""), "counterpart", row_uid=uid, doc_id=did, page=page)
        for u in re.split(r";", unit or ""):
            if u.strip():
                link(ent(u, "UNIT"), "unit", row_uid=uid, doc_id=did, page=page)
        if period:
            d = parse_dt(re.split(r"\s+(?:-|–|to)\s+|-(?=\d{1,2}/)", period)[0])
            exact = bool(re.search(r"\d{1,2}", period) and re.search(r"(19|20)\d\d|\d{1,2}/\d{1,2}/\d{2}", period))
            db.execute("INSERT INTO dates VALUES(?,?,?,?,?,?,?,?)",
                       (d.date().isoformat() if d else None, "event", "exact" if (d and exact) else ("approx" if d else "text"),
                        did, page, uid, None, period[:80]))
    for uid, country in src.execute("SELECT r.uid, c.country FROM row_countries c JOIN rows r USING(uid)"):
        r = src.execute("SELECT doc_id,page FROM rows WHERE uid=?", (uid,)).fetchone()
        for c in re.split(r"/", country):
            if c.strip():
                link(ent(c, "PLACE"), "place", row_uid=uid, doc_id=r[0], page=r[1])

    # ---- write entities
    for (k, typ), i in ents.items():
        db.execute("INSERT INTO entities(id,name,type,category,emails) VALUES(?,?,?,?,?)",
                   (i, names[i].most_common(1)[0][0], typ, (cats[i].most_common(1) or [("", 0)])[0][0],
                    json.dumps(sorted(emails[i]))))
    db.execute("""UPDATE entities SET
        n_rows=(SELECT COUNT(DISTINCT row_uid) FROM links l WHERE l.entity_id=entities.id AND row_uid IS NOT NULL),
        n_docs=(SELECT COUNT(DISTINCT doc_id) FROM links l WHERE l.entity_id=entities.id),
        n_msgs=(SELECT COUNT(DISTINCT message_id) FROM links l WHERE l.entity_id=entities.id AND message_id IS NOT NULL)""")

    # ---- geocode places + org HQs
    for i, name, typ in db.execute("SELECT id,name,type FROM entities WHERE type IN ('PLACE','ORG')").fetchall():
        if typ == "ORG":
            if name in ORG_HQ:
                lbl, la, lo = ORG_HQ[name]
                db.execute("INSERT INTO places VALUES(?,?,?,?,?,?)", (i, la, lo, "", "hq", lbl))
            continue
        k = name.lower().replace("’", "'").strip()
        canon = PLACE_ALIASES.get(k, name)
        if canon.startswith("E&E"):
            canon = "E&E"
        hit = None
        if canon in REGIONS:
            kind = "city" if canon in ("Washington, D.C.", "Hong Kong") else ("country" if canon == "Kosovo" else "region")
            hit = (*REGIONS[canon], "", kind, canon)
        elif canon.lower() in countries and countries[canon.lower()] in centroids:
            iso = countries[canon.lower()]
            hit = (*centroids[iso], iso, "country", canon)
        elif "," in canon:                                   # 'Benghazi, Libya'
            city = canon.split(",")[0].strip().lower()
            if city in cities:
                c = max(cities[city], key=lambda x: x.get("population", 0))
                hit = (c["latitude"], c["longitude"], c["countrycode"], "city", c["name"])
        if hit:
            db.execute("INSERT INTO places VALUES(?,?,?,?,?,?)", (i, *hit))
        else:
            db.execute("INSERT INTO unplaced VALUES(?,?)", (i, "not a place on the map" if NON_GEO.search(name) else "no match"))

    # ---- doc dates + thumbnails
    import fitz
    for did, batch, title, typ, npages, nrows, file, fname in docs:
        dd, how = None, None
        if doc_dates[did]:
            dd, how = min(doc_dates[did]).date().isoformat(), "first message"
        if not dd:
            m = re.search(r"(20[12]\d)[-_ ]?(\d\d)[-_ ]?(\d\d)", fname or "") or re.search(r"(\d\d)[_\-.](\d\d)[_\-.](20[12]\d)", fname or "")
            if m:
                g = m.groups()
                y, mo, da = (g[0], g[1], g[2]) if len(g[0]) == 4 else (g[2], g[0], g[1])
                if 1 <= int(mo) <= 12 and 1 <= int(da) <= 31:
                    dd, how = f"{y}-{mo}-{da}", "file name"
        if not dd and pages[did]:
            m = re.search(r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+20[12]\d", pages[did][0][1])
            d = parse_dt(m.group(0)) if m else None
            if d:
                dd, how = d.date().isoformat(), "first page"
        if not dd and pages[did]:
            alltext = " ".join(t for _, t in pages[did])
            found = [parse_dt(m.group(0)) for m in re.finditer(
                r"(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2},?\s+20[12]\d|\b\d{1,2}/\d{1,2}/20[12]\d\b", alltext)]
            found = [d for d in found if d]
            if found:
                dd, how = max(found).date().isoformat(), "latest date in text"
        thumb = ""
        path = os.path.join(REPO, file or "")
        if file and path.lower().endswith(".pdf") and os.path.exists(path):
            t = os.path.join(OUT, "thumbs", f"{did}.png")
            if not os.path.exists(t):
                try:
                    with fitz.open(path) as pdf:
                        pdf[0].get_pixmap(matrix=fitz.Matrix(0.55, 0.55)).save(t)
                except Exception as e:
                    print("thumb failed", did, e)
            thumb = f"thumbs/{did}.png" if os.path.exists(t) else ""
        about = src.execute("SELECT what_the_document_is FROM documents WHERE id=?", (did,)).fetchone()[0]
        db.execute("INSERT INTO docs VALUES(?,?,?,?,?,?,?,?,?,?,NULL,?)",
                   (did, batch, title, typ, npages, nrows, dd, how, file, thumb, about))
        if dd and how != "first message":
            db.execute("INSERT INTO dates VALUES(?,?,?,?,?,?,?,?)", (dd, "written", "exact", did, 1, None, None, how))

    suggest_merges(db)
    db.execute("INSERT INTO meta VALUES('built',?)", (datetime.now().isoformat(timespec="seconds"),))
    db.commit()
    report(db)
    db.close()
    if os.path.exists(OUT_DB):
        os.remove(OUT_DB)
    os.replace(tmp, OUT_DB)
    print("\nwrote", OUT_DB)


def suggest_merges(db):
    from rapidfuzz import fuzz
    rows = db.execute("SELECT id,name,type,n_docs,emails FROM entities").fetchall()
    by_key = defaultdict(list)
    for i, n, t, nd, em in rows:
        by_key[norm_key(n)].append((i, n, t, nd))
    seen = set()

    def add(keep, merge, reason, score):
        k = tuple(sorted((keep, merge)))
        if keep != merge and k not in seen:
            seen.add(k)
            db.execute("INSERT INTO merge_suggestions(keep_id,merge_id,reason,score) VALUES(?,?,?,?)", (keep, merge, reason, score))

    # 1 known aliases
    for canon, aliases in SEED_ALIASES.items():
        tgt = by_key.get(norm_key(canon))
        if not tgt:
            continue
        keep = max(tgt, key=lambda x: x[3])[0]
        for al in aliases:
            for i, n, t, nd in by_key.get(norm_key(al), []):
                add(keep, i, f"known alias of {canon}", 0.95)
    # 2 same name, different type (e.g. Meta as ORG and as GROUP)
    for k, lst in by_key.items():
        if len(lst) > 1:
            keep = max(lst, key=lambda x: x[3])
            for x in lst:
                if x[0] != keep[0] and "PLACE" not in (x[2], keep[2]):
                    add(keep[0], x[0], "same name, different list", 0.9)
    orgs = [(i, n, nd) for i, n, t, nd, em in rows if t in ("ORG", "UNIT")]
    # 3 acronym <-> full name  (GEC <-> Global Engagement Center)
    acr = defaultdict(list)
    for i, n, nd in orgs:
        a = acronym(n)
        if len(a) >= 2:
            acr[a].append((i, n, nd))
    for i, n, nd in orgs:
        if n.isupper() and 2 <= len(n) <= 6 and n in acr and len(acr[n]) == 1:
            add(acr[n][0][0], i, f"{n} = initials of {acr[n][0][1]}", 0.7)
    # 4 one name starts with the other ('NORC' / 'NORC at the University of Chicago')
    first = defaultdict(list)
    for i, n, nd in orgs:
        first[n.split()[0].lower()].append((i, n, nd))
    for grp in first.values():
        if len(grp) < 2 or len(grp) > 25:
            continue
        for a in grp:
            for b in grp:
                if a[0] != b[0] and len(a[1]) < len(b[1]) and b[1].lower().startswith(a[1].lower() + " ") and len(a[1]) >= 3:
                    add(a[0] if a[2] >= b[2] else b[0], b[0] if a[2] >= b[2] else a[0], "one name extends the other", 0.65)
    # 5 spelling variants
    pool = sorted([(i, n, nd, t) for i, n, t, nd, em in rows if t != "PLACE"], key=lambda x: -x[2])[:2500]
    for x in range(len(pool)):
        for y in range(x + 1, len(pool)):
            a, b = pool[x], pool[y]
            if a[3] != b[3] or abs(len(a[1]) - len(b[1])) > 5 or a[1][:1].lower() != b[1][:1].lower():
                continue
            s = fuzz.ratio(a[1].lower(), b[1].lower())
            if s >= 88:
                add(a[0], b[0], f"similar spelling ({int(s)}%)", s / 100)
    # 6 people: same email, middle initial
    by_email = defaultdict(list)
    for i, n, t, nd, em in rows:
        for e in json.loads(em or "[]"):
            by_email[e].append((i, n, nd))
    for e, lst in by_email.items():
        keep = max(lst, key=lambda x: x[2])
        for x in lst:
            add(keep[0], x[0], f"same email {e}", 0.97)
    people = {norm_key(n): i for i, n, t, nd, em in rows if t == "PERSON"}
    for i, n, t, nd, em in rows:
        toks = n.split()
        if t == "PERSON" and len(toks) >= 3 and norm_key(f"{toks[0]} {toks[-1]}") in people:
            add(people[norm_key(f'{toks[0]} {toks[-1]}')], i, "middle name or initial", 0.9)


def report(db):
    q = lambda s: db.execute(s).fetchall()
    print("\n=== atlas.db")
    for t in ("docs", "threads", "messages", "entities", "links", "places", "unplaced", "dates", "merge_suggestions"):
        print(f"{t:18}", q(f"SELECT COUNT(*) FROM {t}")[0][0])
    print("entities by type ", q("SELECT type,COUNT(*) FROM entities GROUP BY 1 ORDER BY 2 DESC"))
    print("docs with date   ", q("SELECT date_source,COUNT(*) FROM docs GROUP BY 1"))
    print("top people       ", q("SELECT name,n_msgs FROM entities WHERE type='PERSON' ORDER BY n_msgs DESC LIMIT 12"))
    print("unplaced 'no match'", [r[0] for r in q("SELECT e.name FROM unplaced u JOIN entities e ON e.id=u.entity_id WHERE reason='no match'")])
    print("sample merges    ", q("""SELECT a.name,'<-',b.name,s.reason FROM merge_suggestions s
        JOIN entities a ON a.id=s.keep_id JOIN entities b ON b.id=s.merge_id ORDER BY s.score DESC LIMIT 25"""))


if __name__ == "__main__":
    main()
