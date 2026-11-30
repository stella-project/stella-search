import datetime
import html
import json
import logging
import os
import pathlib
import sqlite3
import threading
import time
from contextlib import closing
from html.parser import HTMLParser

import requests
from flask import (Flask, Response, abort, redirect, render_template, request,
                   session, url_for)
from flask_bootstrap import Bootstrap
from flask_wtf import FlaskForm
from wtforms import StringField, SubmitField
from wtforms.validators import DataRequired

logging.basicConfig(
    level=logging.DEBUG,
    format="[%(asctime)s] %(levelname)s in %(module)s (%(lineno)d): %(message)s",
)

STELLA_APP_API = (
    os.environ.get("STELLA_APP_ADDRESS", "http://stella-app:8000") + "/stella/api/v1/"
)
PUB_PATH = os.environ.get("PUB_PATH", "../data/index/publication.jsonl")
# SQLite lookup store built from PUB_PATH; defaults to PUB_PATH + ".sqlite".
CORPUS_DB = os.environ.get("CORPUS_DB") or None

# Optional product images: an Arrow file (IPC stream or file, e.g. a Hugging Face
# `datasets` cache file) with one row per document holding its id and image bytes.
# Normalized once into an SQLite store like the corpus. Leave IMAGE_PATH unset for
# corpora without images; the result page then shows no image column.
IMAGE_PATH = os.environ.get("IMAGE_PATH") or None
IMAGE_DB = os.environ.get("IMAGE_DB") or None
IMAGE_ID_FIELD = os.environ.get("IMAGE_ID_FIELD", "doc_id")
IMAGE_FIELD = os.environ.get("IMAGE_FIELD", "img")

DATE_FMT = "%Y-%m-%d %H:%M:%S"


def _field_candidates(env_var, default):
    """Comma-separated list of source field names, tried in order."""
    return [f.strip() for f in os.environ.get(env_var, default).split(",") if f.strip()]


# Mapping from the internal document schema to the field names of the corpus.
# Each entry lists source fields tried in order; the first non-empty one wins.
# Required: id, title, text. Optional: type, date, source, url, brand, color, bullets.
# Optional fields are shown when a document has them and silently left out otherwise.
FIELD_MAP = {
    "id": _field_candidates("ID_FIELD", "id,docid,_id"),
    "title": _field_candidates("TITLE_FIELD", "title"),
    "text": _field_candidates("TEXT_FIELD", "abstract,text,contents,body"),
    "type": _field_candidates("TYPE_FIELD", "type"),
    "date": _field_candidates("DATE_FIELD", "date"),
    "source": _field_candidates("SOURCE_FIELD", "source,publisher"),
    "url": _field_candidates("URL_FIELD", "url"),
    "brand": _field_candidates("BRAND_FIELD", "brand"),
    "color": _field_candidates("COLOR_FIELD", "color"),
    # List field: a JSON list or a newline-separated string (e.g. product bullet points).
    "bullets": _field_candidates("BULLETS_FIELD", "bullets,features"),
}
LIST_FIELDS = {"bullets"}

# Unmapped corpus fields are kept in `meta` and listed under "Item details"
# on the detail page; fields named here are not shown there.
HIDE_FIELDS = set(_field_candidates("HIDE_FIELDS", ""))

# Length of the text snippet shown on the result page (full text on the detail page).
SNIPPET_LENGTH = int(os.environ.get("SNIPPET_LENGTH", 300))

# Whether the detail page requests recommendations from the STELLA app.
# Disable when the STELLA app has no recommender configured.
RECOMMENDATIONS_ENABLED = os.environ.get("RECOMMENDATIONS", "true").strip().lower() not in (
    "0", "false", "no", "off", "",
)

# A STELLA session (sid) ends after this many seconds without user activity.
SESSION_TIMEOUT = int(os.environ.get("SESSION_TIMEOUT", 5 * 60))

# State of the most recently shown result lists (single-user demo, module-level).
# Each entry holds the list returned by the STELLA app, its result id (rid),
# the time it was shown, and the clicks recorded on it so far (docid -> click date).
result_lists = {
    "RANK": {"items": [], "rid": None, "start": None, "clicks": {}},
    "REC_PUB": {"items": [], "rid": None, "start": None, "clicks": {}},
}


class _TextExtractor(HTMLParser):
    """Collects the text of an HTML fragment, breaking lines at block elements."""

    BLOCK_TAGS = {"p", "br", "div", "li", "ul", "ol", "tr", "table",
                  "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def _clean(text):
    """Strip HTML markup (some corpora, e.g. product descriptions, contain it)
    and normalize whitespace, keeping paragraph breaks as single newlines."""
    if "<" in text and ">" in text:
        parser = _TextExtractor()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    elif "&" in text:
        text = html.unescape(text)
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _as_text(value):
    """Flatten a raw field value (str, number, list, ...) into a string."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(_as_text(v) for v in value if v is not None).strip()
    return _clean(str(value).strip())


def _as_list(value):
    """Turn a raw field value into a list of non-empty strings."""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else str(value).splitlines()
    return [text for text in (_as_text(v) for v in items) if text]


def _lookup(record, candidates, as_list=False):
    for field in candidates:
        value = (_as_list if as_list else _as_text)(record.get(field))
        if value:
            return value
    return [] if as_list else ""


def _snippet(text, length=SNIPPET_LENGTH):
    text = " ".join(text.split())
    if len(text) <= length:
        return text
    return text[:length].rsplit(" ", 1)[0] + " …"


def normalize_doc(record):
    """Map a raw corpus record onto the internal schema
    {id, title, text, snippet, type, date, source, url, brand, color, bullets, meta}.
    Returns None if the record has no id."""
    doc = {key: _lookup(record, candidates, as_list=key in LIST_FIELDS)
           for key, candidates in FIELD_MAP.items()}
    if not doc["id"]:
        return None
    if not doc["title"]:
        doc["title"] = doc["id"]
    doc["snippet"] = _snippet(doc["text"] or " ".join(doc["bullets"]))
    used = {f for candidates in FIELD_MAP.values() for f in candidates}
    doc["meta"] = {k: v for k, v in record.items() if k not in used}
    return doc


def _label(field):
    return field.replace("_", " ").strip().capitalize()


def info_rows(doc):
    """(label, value) pairs for the "Item details" table: the optional
    mapped fields plus every non-empty unmapped field of the record."""
    rows = [(label, doc.get(key)) for key, label in
            (("brand", "Brand"), ("color", "Color"), ("type", "Type"),
             ("date", "Date"), ("source", "Source"))]
    for field, value in (doc.get("meta") or {}).items():
        if field not in HIDE_FIELDS and not isinstance(value, dict):
            rows.append((_label(field), _as_text(value)))
    return [(label, value) for label, value in rows if value]


class SQLiteStore:
    """Read-only key -> value lookup backed by an SQLite file that is built once
    from a source file and only rebuilt when the source or its settings change,
    so the data never has to fit into memory and restarts are instant.

    Subclasses define `label`, `settings()` and `records()`; the latter yields
    (key, value) pairs in source order (later duplicates win)."""

    SCHEMA_VERSION = 1
    BATCH_SIZE = 10000
    label = "store"
    value_type = "TEXT"

    def __init__(self, src_path, db_path=None):
        self.src_path = src_path
        self.db_path = db_path or src_path + ".sqlite"
        self._ready = False
        self._lock = threading.Lock()
        self._local = threading.local()

    def settings(self):
        return {}

    def records(self):
        raise NotImplementedError

    def _signature(self):
        stat = os.stat(self.src_path)
        return json.dumps({
            "schema": self.SCHEMA_VERSION,
            "size": stat.st_size,
            "mtime": stat.st_mtime_ns,
            "settings": self.settings(),
        }, sort_keys=True)

    def _stored_signature(self):
        if not os.path.exists(self.db_path):
            return None
        try:
            with closing(sqlite3.connect(self.db_path)) as con:
                row = con.execute("SELECT value FROM meta WHERE key = 'signature'").fetchone()
            return row[0] if row else None
        except sqlite3.Error:
            return None

    @property
    def available(self):
        self.ensure_ready()
        return os.path.exists(self.db_path)

    def ensure_ready(self):
        """Build the SQLite store if it is missing or stale. Safe to call repeatedly."""
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            if not os.path.exists(self.src_path):
                logging.error("%s file %s not found; it cannot be displayed",
                              self.label.capitalize(), self.src_path)
            else:
                signature = self._signature()
                if self._stored_signature() != signature:
                    try:
                        self._build(signature)
                    except Exception:
                        logging.exception("Building %s store %s failed", self.label, self.db_path)
                else:
                    logging.info("Using %s store %s", self.label, self.db_path)
            self._ready = True

    def _build(self, signature):
        logging.info("Building %s store %s from %s (one-time, may take a while)",
                     self.label, self.db_path, self.src_path)
        tmp_path = self.db_path + ".tmp"
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        indexed = 0
        with closing(sqlite3.connect(tmp_path)) as con:
            con.execute("PRAGMA journal_mode = OFF")
            con.execute("PRAGMA synchronous = OFF")
            con.execute("CREATE TABLE docs (id TEXT PRIMARY KEY, doc %s NOT NULL)" % self.value_type)
            con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            batch = []
            for record in self.records():
                batch.append(record)
                if len(batch) >= self.BATCH_SIZE:
                    con.executemany("INSERT OR REPLACE INTO docs VALUES (?, ?)", batch)
                    indexed += len(batch)
                    batch = []
                    if indexed % 100000 == 0:
                        logging.info("Indexed %s %s entries ...", indexed, self.label)
            con.executemany("INSERT OR REPLACE INTO docs VALUES (?, ?)", batch)
            indexed += len(batch)
            con.execute("INSERT INTO meta VALUES ('signature', ?)", (signature,))
            con.commit()
        # Swap in atomically so a crashed build never leaves a half-written store.
        os.replace(tmp_path, self.db_path)
        logging.info("Indexed %s %s entries from %s", indexed, self.label, self.src_path)

    def _connection(self):
        con = getattr(self._local, "con", None)
        if con is None:
            uri = pathlib.Path(self.db_path).resolve().as_uri() + "?mode=ro"
            con = sqlite3.connect(uri, uri=True)
            self._local.con = con
        return con

    def _get_raw(self, key):
        if key is None or not self.available:
            return None
        row = self._connection().execute(
            "SELECT doc FROM docs WHERE id = ?", (str(key),)
        ).fetchone()
        return row[0] if row else None

    def __contains__(self, key):
        if key is None or not self.available:
            return False
        return self._connection().execute(
            "SELECT 1 FROM docs WHERE id = ?", (str(key),)
        ).fetchone() is not None


class CorpusStore(SQLiteStore):
    """id -> normalized doc, built from the JSONL corpus at PUB_PATH."""

    SCHEMA_VERSION = 2  # 2: brand/color/bullets fields, HTML stripping
    label = "corpus"

    def settings(self):
        return {"field_map": FIELD_MAP, "snippet_length": SNIPPET_LENGTH}

    def records(self):
        skipped = with_text = 0
        with open(self.src_path) as jl:
            for line_no, line in enumerate(jl, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    doc = normalize_doc(json.loads(line))
                except json.JSONDecodeError as e:
                    logging.warning("%s:%s is not valid JSON: %s", self.src_path, line_no, e)
                    doc = None
                if doc is None:
                    skipped += 1
                    continue
                with_text += bool(doc["text"] or doc["bullets"])
                yield doc["id"], json.dumps(doc)
        if skipped:
            logging.warning("Skipped %s records without id (fields tried: %s) in %s",
                            skipped, FIELD_MAP["id"], self.src_path)
        if not with_text:
            logging.warning("No document has text (fields tried: %s); set TEXT_FIELD", FIELD_MAP["text"])

    def get(self, docid, default=None):
        raw = self._get_raw(docid)
        return json.loads(raw) if raw else default


class ImageStore(SQLiteStore):
    """id -> image bytes, built from an Arrow file with an id column and an
    image column (raw bytes, or a {bytes, path} struct as written by Hugging Face
    `datasets`). Requires pyarrow only while building."""

    label = "image"
    value_type = "BLOB"
    BATCH_SIZE = 2000

    def settings(self):
        return {"id_field": IMAGE_ID_FIELD, "image_field": IMAGE_FIELD}

    def _batches(self):
        import pyarrow as pa
        source = pa.memory_map(self.src_path)
        try:
            reader = pa.ipc.open_file(source)
            return (reader.get_batch(i) for i in range(reader.num_record_batches))
        except pa.ArrowInvalid:
            source.seek(0)
            return pa.ipc.open_stream(source)

    def records(self):
        skipped = 0
        for batch in self._batches():
            names = batch.schema.names  # .index() raises if a configured column is missing
            ids = batch.column(names.index(IMAGE_ID_FIELD)).to_pylist()
            images = batch.column(names.index(IMAGE_FIELD)).to_pylist()
            for docid, image in zip(ids, images):
                if isinstance(image, dict):
                    image = image.get("bytes")
                if docid is None or not image:
                    skipped += 1
                    continue
                yield str(docid), sqlite3.Binary(image)
        if skipped:
            logging.warning("Skipped %s rows without id or image bytes in %s", skipped, self.src_path)

    def get(self, docid):
        return self._get_raw(docid)


def image_mimetype(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def with_image(doc):
    """Attach the URL of the document's image, if there is one."""
    if image_store is not None and doc.get("id") in image_store:
        doc["image"] = url_for("image", docid=doc["id"])
    return doc


def doc_list(id_list):
    """Resolve doc ids to corpus documents, dropping ids missing from the corpus."""
    docs = []
    for docid in id_list:
        doc = publication_corpus.get(docid)
        if doc is None:
            logging.warning("Doc %s returned by STELLA is not in the local corpus", docid)
            continue
        docs.append(with_image(doc))
    return docs


def set_result_list(result_type, items, rid):
    """Remember a newly shown result list and reset its recorded clicks."""
    result_lists[result_type] = {
        "items": list(items),
        "rid": rid,
        "start": datetime.datetime.now(),
        "clicks": {},
    }


def current_sid():
    """Return the STELLA session id of this user, or None if there is none or
    it expired. Any activity within the timeout keeps the session alive."""
    now = time.time()
    if session.get("sid") and now - session.get("last_seen", 0) > SESSION_TIMEOUT:
        logging.info("STELLA session %s expired", session["sid"])
        session.pop("sid", None)
    session["last_seen"] = now
    return session.get("sid")


def remember_sid(header):
    """Store the session id the STELLA app assigned (or confirmed) and link
    the logged-in user to it."""
    sid = (header or {}).get("sid")
    if sid:
        session["sid"] = sid
        session["last_seen"] = time.time()
        link_site_user(sid)


def link_site_user(sid):
    """Tell the STELLA app which site user the session `sid` belongs to.
    Sent once per (session, user) pair, i.e. right after a session is created
    or when the user logs in during a running session."""
    user = session.get("site_user")
    if not sid or not user or session.get("linked") == [sid, user]:
        return
    url = STELLA_APP_API + "sessions/" + str(sid) + "/user"
    try:
        resp = requests.post(url, data={"site_user": user})
    except requests.RequestException as e:
        logging.error("Linking user %s to session %s failed: %s", user, sid, e)
        return
    if resp.status_code not in (200, 201):
        logging.error("Linking user %s to session %s failed with status code %s: %s",
                      user, sid, resp.status_code, resp.text)
        return
    session["linked"] = [sid, user]
    logging.info("Linked user %s to session %s", user, sid)


def send_feedback(result_type, docid):
    """Record a click on `docid` in the given result list and send the
    accumulated, actual clicks for that list to the STELLA app."""
    state = result_lists.get(result_type)
    if state is None or state["rid"] is None:
        return
    if docid not in {item.get("docid") for item in state["items"]}:
        logging.warning("Clicked doc %s is not part of the current %s list", docid, result_type)
        return

    now = datetime.datetime.now()
    state["clicks"].setdefault(docid, now.strftime(DATE_FMT))

    # Rank positions are 1-based, matching the STELLA app API.
    click_dict = {}
    for rank, item in enumerate(state["items"], start=1):
        click_date = state["clicks"].get(item.get("docid"))
        click_dict[str(rank)] = {
            "docid": item.get("docid"),
            "type": item.get("type"),
            "clicked": click_date is not None,
            "date": click_date,
        }

    payload = {
        "start": state["start"].strftime(DATE_FMT),
        "end": now.strftime(DATE_FMT),
        "interleave": True,
        "clicks": json.dumps(click_dict),
    }

    endpoint = "ranking" if result_type == "RANK" else "recommendation"
    url = STELLA_APP_API + endpoint + "/" + str(state["rid"]) + "/feedback"
    try:
        feedback_req = requests.post(url, data=payload)
    except requests.RequestException as e:
        logging.error("Feedback request to %s failed: %s", url, e)
        return

    if feedback_req.status_code not in (200, 201):
        logging.error(
            "Feedback request failed with status code %s: %s",
            feedback_req.status_code,
            feedback_req.text,
        )
        return

    logging.info("FEEDBACK RESPONSE (%s %s): %s", endpoint, state["rid"], feedback_req.text)


class SearchForm(FlaskForm):
    query = StringField("", validators=[DataRequired()])
    submit = SubmitField("Search")


app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "udonotknow")
bootstrap = Bootstrap()
bootstrap.init_app(app)


@app.context_processor
def template_globals():
    # The search box lives in the header of every page; on a detail page it
    # keeps the query of the result list the user came from.
    query = request.args.get("query")
    if query is None and request.endpoint == "detail":
        query = result_lists["RANK"].get("query")
    return {
        "search_query": query or "",
        "last_query": result_lists["RANK"].get("query"),
        "show_images": image_store is not None,
        "site_user": session.get("site_user"),
    }


def _safe_next(target):
    """Only redirect back to paths on this site."""
    return target if target and target.startswith("/") and not target.startswith("//") else "/"


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = _safe_next(request.values.get("next"))
    error = None
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            error = "Please enter your name."
        else:
            previous = session.get("site_user")
            if previous and previous != name:
                # A different person takes over: start a fresh STELLA session
                # instead of attributing the previous user's session to them.
                session.pop("sid", None)
            session["site_user"] = name
            # Link a session that is already running; new sessions are linked
            # as soon as the STELLA app creates them (see remember_sid).
            link_site_user(current_sid())
            return redirect(next_url)
    return render_template("login.html", error=error, next_url=next_url)


@app.route("/logout", methods=["POST"])
def logout():
    session.pop("site_user", None)
    session.pop("linked", None)
    # Interactions after logout belong to a new, anonymous session.
    session.pop("sid", None)
    return redirect(_safe_next(request.form.get("next")))


@app.route("/image/<string:docid>")
def image(docid):
    data = image_store.get(docid) if image_store is not None else None
    if not data:
        abort(404)
    resp = Response(data, mimetype=image_mimetype(data))
    resp.cache_control.public = True
    resp.cache_control.max_age = 24 * 3600
    return resp


@app.route("/", methods=["GET"])
def index():
    # The search is a GET form (/?query=...) so the result page has its own URL:
    # with POST, Chrome refuses to go back to it without resubmitting the form.
    results = []
    form = SearchForm(formdata=request.args, meta={"csrf": False})

    try:
        if "query" in request.args and form.validate():
            query = form.query.data
            state = result_lists["RANK"]
            if state.get("query") == query and state["rid"] is not None:
                # Navigating back to the same result page: show the list the user
                # already saw instead of requesting (and logging) a new ranking,
                # so further clicks are added to the same result's feedback.
                logging.info("Reusing ranking %s for query: %s", state["rid"], query)
                return render_template("index.html",
                                       results=doc_list([d["docid"] for d in state["items"]]))
            params = {"query": query}
            sid = current_sid()
            if sid:
                params["sid"] = sid
            req = requests.get(STELLA_APP_API + "ranking", params=params).json()
            if not req.get("header"):
                logging.error("Could not retrieve ranking for query: %s", query)
                return render_template("index.html", results=results)
            else:
                logging.info(req)

            remember_sid(req.get("header"))
            ranking_list = list(req.get("body").values())
            set_result_list("RANK", ranking_list, req.get("header").get("rid"))
            result_lists["RANK"]["query"] = query

            id_list = [doc["docid"] for doc in ranking_list]

            results = doc_list(id_list)

            logging.info("Retrieved %s results for query: %s", len(results), query)

    except Exception as e:
        logging.error("ERROR %s", e)

    return render_template("index.html", results=results)


def item_details(id):
    return {
        "title": "title goes here",
        "id": id,
        "date": "date goes here",
        "publisher": "publisher goes here",
        "type": "type goes here",
    }


def get_recommendations(docid):
    """Fetch recommendations for `docid` from the STELLA app and return the
    top similar documents. Returns [] if recommendations are disabled or the
    STELLA app has none (e.g. no recommender configured), so the detail page
    still renders."""
    if not RECOMMENDATIONS_ENABLED:
        return []
    params = {"itemid": docid}
    sid = current_sid()
    if sid:
        params["sid"] = sid
    url = STELLA_APP_API + "recommendation"
    try:
        resp = requests.get(url, params=params)
        resp.raise_for_status()
        req = resp.json()
    except (requests.RequestException, ValueError) as e:
        logging.error("Could not retrieve recommendations for %s from %s: %s", docid, url, e)
        return []

    logging.info(req)
    header, body = req.get("header") or {}, req.get("body") or {}
    remember_sid(header)
    if not body:
        return []

    set_result_list("REC_PUB", body.values(), header.get("rid"))
    return doc_list([v["docid"] for v in body.values()])[:3]


@app.route("/detail/<string:docid>/<string:result_type>", methods=["GET"])
def detail(docid, result_type):
    send_feedback(result_type, docid)

    document = with_image(publication_corpus.get(docid) or {"id": docid, "title": docid, "text": ""})
    similar_items = get_recommendations(docid)

    return render_template(
        "detail.html",
        document=document,
        info=info_rows(document),
        similar_items=similar_items,
        show_recommendations=RECOMMENDATIONS_ENABLED,
    )


publication_corpus = CorpusStore(PUB_PATH, CORPUS_DB)
image_store = ImageStore(IMAGE_PATH, IMAGE_DB) if IMAGE_PATH else None


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    # Build/validate the store before serving, not on the first request.
    publication_corpus.ensure_ready()
    if image_store is not None:
        image_store.ensure_ready()
    if port == 5000:
        app.debug = True

    app.run(host="0.0.0.0", port=port)
