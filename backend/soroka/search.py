"""Search behind an interface: PostgreSQL FTS (russian + english snowball stemming, greek for text in Greek) + pg_trgm
typo tolerance.
Russian morphology: the russian snowball stemmer maps договор/договора/договору to one lexeme.
ё/е: normalized to е on both index and query side. Prefix search: every term is also a prefix (:*)."""
import bisect
import hashlib
import re

from sqlalchemy import Integer, case, func, literal, select, text, true, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session as DB, defer

from . import models as m

_GR = "ΆΈ-ώ"  # Greek letters, with and without accents (U+0386, U+0388-U+03CE)
_W = "0-9A-Za-zА-Яа-яЁё" + _GR  # the letters and digits words are made of
WORD_RE = re.compile(f"[{_W}]+")
GREEK = re.compile(f"[{_GR}]")
# Text indexed with word positions (hit lines, phrases, ranking). Further on, a document's words are indexed without
# positions, each once: still found by them, as long as there are not more than MAX_REST_WORDS of them.
MAX_BODY = 400_000
MAX_REST_WORDS = 20_000


# Queries are split into words by WORD_RE, but PostgreSQL's text parser keeps things like "IMG_1A2B.jpg",
# "12.05.2024" or "user@mail.ru" as ONE token (file / host / e-mail), so their parts could not be found.
# Indexed text therefore gets an invisible break (zero-width space) after every punctuation character: the parser
# then sees the same words the query does, and the text still reads the same when shown as a search hit.
ZWSP = "\u200b"  # zero-width space
PART = "\x04"  # separates title / meta / body inside document.search_text
_PUNCT = re.compile(f"([^{_W}\\s])")
# the marks and separators of stored text, made spaces (a regex: str.translate with a table takes ~20x as long on
# Cyrillic text, 76 ms for 400k characters, and hit locating ran it over whole documents many times per search)
_CTRL = re.compile(f"[\x01-\x04{ZWSP}]")


def norm(s: str) -> str:
    return (s or "").replace("ё", "е").replace("Ё", "Е")


def prepare(s: str) -> str:
    """Text as it is indexed and stored for hit display."""
    return _PUNCT.sub(lambda mo: mo.group(1) + ZWSP, _CTRL.sub(" ", norm(s)))


def document_meta_parts(doc: m.Document) -> list[tuple[str, str]]:
    """Searchable metadata as (where, text): `where` names the field shown in the document's info panel
    (chat, sender, caption, email, reply, context:<index in event.context>, tags)."""
    ev = doc.ingest_event
    parts: list[tuple[str, str]] = []
    if ev:
        parts += [("chat", ev.chat_name), ("sender", ev.sender_name), ("sender", ev.sender_phone),
                  ("sender", ev.sender_username), ("sender", ev.sender_email), ("caption", ev.caption),
                  ("source", ev.platform)]
        ex = ev.extra or {}
        parts += [("email", str(ex.get(k, ""))) for k in ("subject", "from", "to", "cc", "body")]
        if ev.reply_to:
            parts.append(("reply", str(ev.reply_to.get("text", ""))))
        parts += [(f"context:{i}", str(c.get("text", "")) + " " + str(c.get("sender", "")))
                  for i, c in enumerate(ev.context or [])]
    parts += [("tags", t.name.replace("/", " ")) for t in doc.tags]
    return [(w, p) for w, p in parts if p]


def document_meta_text(doc: m.Document, filenames: list[str]) -> str:
    return "\n".join([f for f in filenames if f] + [p for _, p in document_meta_parts(doc)])


def _plain(s: str) -> str:
    """A piece of indexed text the way split_hits returns it: normalized, single spaces."""
    return " ".join(_CTRL.sub(" ", norm(s)).split())


class _Locator:
    """Finds which of several labelled pieces of text a search hit comes from."""

    def __init__(self, pieces: list[tuple[object, str]]):
        self.text, self.starts, self.labels, self.cursor = "", [], [], 0
        for label, raw in pieces:
            p = _plain(raw)
            if not p:
                continue
            if self.text:
                self.text += " "
            self.starts.append(len(self.text))
            self.labels.append(label)
            self.text += p

    def find(self, hit: str):
        """hit: fragment with \\x01…\\x02 marks. Returns the label of the piece holding its first marked word."""
        a = hit.find("\x01")
        plain = hit.replace("\x01", "").replace("\x02", "")
        pos = self.text.find(plain, self.cursor)  # hits come in text order: the same phrase twice -> two places
        if pos < 0:
            pos = self.text.find(plain)
        if pos >= 0:
            self.cursor = pos + 1
            pos += a
        else:  # the fragment runs over something that is not in the pieces: fall back to the word itself
            pos = self.text.find(hit[a + 1:hit.find("\x02", a)])
        if pos < 0:
            return None
        return self.labels[bisect.bisect_right(self.starts, pos) - 1]


def locate_hits(doc: m.Document, where: str, hits: list[str], locators: dict | None = None) -> list[dict]:
    """Adds to every title or context hit where exactly it is, so the UI can open that place: context -> field (see
    document_meta_parts). Text hits come with their page (page_hits).
    locators: one dict per document kept across calls, so its metadata is prepared once, not once per call."""
    if not hits:
        return []
    if where == "title":
        return [{"where": "title", "text": h} for h in hits]
    locators = {} if locators is None else locators
    if where not in locators:
        locators[where] = _Locator(document_meta_parts(doc))
    loc = locators[where]
    loc.cursor = 0  # each call's hits are in text order on their own
    out = []
    for h in hits:
        field = loc.find(h)
        # not in any metadata field: the word is in the original file name, which opens like a title hit
        out.append({"where": "context", "text": h, "field": field} if field else {"where": "title", "text": h})
    return out


def index_document(db: DB, doc: m.Document) -> None:
    index_documents(db, [doc])


def index_documents(db: DB, docs: list[m.Document]) -> None:
    """Writes the documents' search text and vector, and adds their words to the typo-tolerance vocabulary. A fixed
    number of queries however many documents (tagging a few hundred at once indexed them four queries each)."""
    if not docs:
        return
    db.flush()
    versions = {v.id: v.page_ids or [] for v in db.query(m.DocumentVersion).filter(
        m.DocumentVersion.id.in_([d.current_version_id for d in docs if d.current_version_id] or [-1]))}
    page_ids = {d.id: versions.get(d.current_version_id, []) for d in docs}
    names: dict[int, str] = dict(db.query(m.Page.id, m.FileOriginal.filename)
                                 .join(m.FileOriginal, m.Page.file_original_id == m.FileOriginal.id)
                                 .filter(m.Page.id.in_({p for ps in page_ids.values() for p in ps} or [-1])))
    rows, words = [], set()
    for doc in docs:
        filenames = list(dict.fromkeys(names[p] for p in page_ids[doc.id] if p in names))
        title = prepare(doc.title)
        meta = prepare(document_meta_text(doc, filenames))
        body = prepare((doc.content or "")[:MAX_BODY])
        rest = _rest_words(body, (doc.content or "")[MAX_BODY:])
        doc.search_text = PART.join([title, meta, body])
        rows.append({"title": title, "meta": meta, "body": body, "rest": rest, "id": doc.id,
                     # stemmed in Greek only where there is Greek (the other text would only add duplicate words)
                     **{"g" + k: v if GREEK.search(v) else ""
                        for k, v in (("title", title), ("meta", meta), ("body", body), ("rest", rest))}})
        words |= {w.lower() for w in WORD_RE.findall(title + " " + meta + " " + body)
                  if 3 <= len(w) <= 40 and not w.isdigit()}
    db.flush()
    db.execute(text("""
        UPDATE document SET search_vector =
            setweight(to_tsvector('russian', :title), 'A') || setweight(to_tsvector('english', :title), 'A') ||
            setweight(to_tsvector('russian', :meta), 'B') || setweight(to_tsvector('english', :meta), 'B') ||
            setweight(to_tsvector('russian', :body), 'C') || setweight(to_tsvector('english', :body), 'D') ||
            setweight(to_tsvector('greek', :gtitle), 'A') || setweight(to_tsvector('greek', :gmeta), 'B') ||
            setweight(to_tsvector('greek', :gbody), 'C') ||
            strip(to_tsvector('russian', :rest)) || strip(to_tsvector('english', :rest)) ||
            strip(to_tsvector('greek', :grest))
        WHERE id = :id"""), rows)
    if words:
        db.execute(text("INSERT INTO search_word(word) SELECT unnest(CAST(:w AS text[])) ON CONFLICT DO NOTHING"),
                   {"w": sorted(words)})
    index_pages(db, {doc.id: doc.content or "" for doc in docs})


# ---------------------------------------------------------------- pages: where in a document the words are
# Every page of a document's text has its own row in search_page (document, its index in the current version, the
# page's text as indexed, its words): a search reads hit lines from the few pages of a result that hold the words,
# not from the whole text (up to 400k characters for each of 20 results took seconds), and the page a hit is on
# comes with it.
PAGE_UPSERT = text("""
    INSERT INTO search_page (document_id, page_no, text, vector)
    VALUES (:d, :n, :t, to_tsvector('russian', :t) || to_tsvector('english', :t) || to_tsvector('greek', :g))
    ON CONFLICT (document_id, page_no) DO UPDATE SET text = EXCLUDED.text, vector = EXCLUDED.vector""")


def page_rows(content: str) -> dict[int, str]:
    """A document's text (pages joined by form feeds) -> {page index: the page's text as indexed}, empty pages left
    out."""
    return {n: t for n, t in enumerate(prepare(p).strip() for p in content.split("\f")) if t}


def index_pages(db, contents: dict[int, str]) -> None:
    """Writes the documents' page rows (contents: document id -> its text). Pages whose text is unchanged are left
    as they are (a tag renamed on many documents changes no page)."""
    if not contents:
        return
    old: dict[tuple[int, int], str] = {(d, n): h for d, n, h in db.execute(
        text("SELECT document_id, page_no, md5(text) FROM search_page WHERE document_id = ANY(:ids)"),
        {"ids": list(contents)})}
    upsert, keep = [], set()
    for d, content in contents.items():
        for n, t in page_rows(content).items():
            keep.add((d, n))
            if old.get((d, n)) != hashlib.md5(t.encode()).hexdigest():
                upsert.append({"d": d, "n": n, "t": t, "g": t if GREEK.search(t) else ""})
    gone = [{"d": d, "n": n} for d, n in old if (d, n) not in keep]
    if gone:
        db.execute(text("DELETE FROM search_page WHERE document_id = :d AND page_no = :n"), gone)
    if upsert:
        db.execute(PAGE_UPSERT, upsert)


def _rest_words(body: str, rest: str) -> str:
    """The words of a document's text past MAX_BODY that its first part does not have, each once (a tsvector holds
    at most 1 MB: 2,000 more pages of words with positions would not fit)."""
    if not rest:
        return ""
    head = {w.lower() for w in WORD_RE.findall(body)}
    new = dict.fromkeys(w for w in (w.lower() for w in WORD_RE.findall(norm(rest))) if w not in head)
    return " ".join(list(new)[:MAX_REST_WORDS])


# Documents indexed again in the request that changed their tags; more than this go to a background job (reindex_job):
# renaming a tag on 60 documents held the request for 1.4 s, and the documents' rows locked (their page jobs waited)
REINDEX_INLINE = 20
REINDEX_BATCH = 50


def reindex_now_or_later(db: DB, doc_ids: list[int]) -> list[int]:
    """Indexes the documents again now when they are few (the caller commits); returns those left for reindex_job,
    to be queued once the change is committed (jobs.enqueue_reindex)."""
    if len(doc_ids) > REINDEX_INLINE:
        return list(doc_ids)
    db.flush()
    index_documents(db, db.query(m.Document).filter(m.Document.id.in_(doc_ids or [-1])).populate_existing().all())
    return []


def reindex_job(doc_ids: list[int]) -> None:
    """Job: index these documents again, REINDEX_BATCH at a time, each batch committed on its own (no row stays
    locked for long). The rows are locked before they are read, in id order (the lock finalize_document takes): read
    first, a page job's new text committed meanwhile was indexed over with the old one, and the document was no
    longer found by its new words."""
    from .db import SessionLocal
    ids = sorted(set(doc_ids))
    for i in range(0, len(ids), REINDEX_BATCH):
        part = ids[i:i + REINDEX_BATCH]
        with SessionLocal() as db:
            db.execute(text("SELECT id FROM document WHERE id = ANY(:ids) ORDER BY id FOR UPDATE"), {"ids": part})
            index_documents(db, db.query(m.Document).filter(m.Document.id.in_(part)).populate_existing().all())
            db.commit()


def prune_vocabulary(db: DB) -> int:
    """Drop the typo-tolerance words no document contains any more (deleted or edited documents) and add any
    missing; index_document only ever adds. The words are gathered first, so ingests are not held up. Commits.
    Returns how many words were dropped."""
    db.execute(text("CREATE TEMP TABLE vocab_now ON COMMIT DROP AS "
                    "SELECT DISTINCT lower(w) AS word FROM document, regexp_split_to_table(search_text, :sep) w "
                    "WHERE length(w) BETWEEN 3 AND 40 AND w !~ '^[0-9]+$'"), {"sep": f"[^{_W}]+"})
    db.execute(text("CREATE INDEX ON vocab_now (word)"))
    gone = db.execute(text("DELETE FROM search_word s WHERE NOT EXISTS (SELECT 1 FROM vocab_now v WHERE v.word = s.word)")).rowcount
    db.execute(text("INSERT INTO search_word(word) SELECT word FROM vocab_now ON CONFLICT DO NOTHING"))
    db.commit()
    return gone


def current_page_ids(db: DB, doc: m.Document) -> list[int]:
    if not doc.current_version_id:
        return []
    v = db.get(m.DocumentVersion, doc.current_version_id)
    return list(v.page_ids) if v else []


# A document's text columns (all its pages' text, the search text, the search vector), for loading a document
# without them: up to a few MB for a long document, loaded only when used
NO_TEXT = (defer(m.Document.content), defer(m.Document.search_text), defer(m.Document.search_vector))


def documents_with_page(db: DB, page_id: int) -> list[m.Document]:
    """The documents whose current version contains the page (a page can be in several: a split, a combine).
    Without their text (asked on every page job)."""
    return db.query(m.Document).options(*NO_TEXT) \
        .join(m.DocumentVersion, m.DocumentVersion.id == m.Document.current_version_id) \
        .filter(m.DocumentVersion.page_ids.op("@>")(func.jsonb_build_array(page_id))).all()


FUZZY_MIN_SIMILARITY = 0.3  # pg_trgm's default: уплоты -> уплаты is about 0.33


def _term_query(db: DB, term: str):
    t = norm(term.lower())
    # a single letter is matched as a whole word only: as a prefix it would match every word starting with it
    lex = f"{t}:*" if len(t) >= 2 else t
    q = _any_config(lex)
    if GREEK.search(t) and len(t) >= 5 and t[-1] in "οό":
        # the Greek stemmer cuts the plural of -ιο nouns shorter than the singular (τιμολόγιο -> τιμολογι, τιμολόγια
        # -> τιμολο; βιβλίο, δελτίο, λογιστήριο ...): the plural's stem, a prefix of the singular's, finds both
        q = q.op("||")(func.to_tsquery("greek", literal(t[:-1] + ("α" if t[-1] == "ο" else "ά") + ":*")))
    if len(t) >= 4 and not t.isdigit():
        # typo tolerance, only for a word the documents do not contain as typed: a correctly spelled word must
        # not drag in look-alikes (доходах -> походах). Known: the first vocabulary word from t on in byte order
        # starts with t. Not LIKE 't%': once the statement is prepared (from its 6th run on a connection) that plan
        # cannot use the index and read all the words, 11 ms at 128k words, for every typo.
        known = db.execute(text("SELECT word FROM search_word WHERE word ~>=~ :t ORDER BY word USING ~<~ LIMIT 1"),
                           {"t": t}).scalar()
        if not (known or "").startswith(t):
            similar = [r[0] for r in db.execute(
                text("SELECT word FROM search_word WHERE word % :t AND word <> :t AND similarity(word, :t) >= :s "
                     "ORDER BY similarity(word, :t) DESC LIMIT 3"), {"t": t, "s": FUZZY_MIN_SIMILARITY}).all()]
            for w in similar:  # in every language, like the word itself (english look-alikes were never found)
                q = q.op("||")(_any_config(norm(w)))
    return q


def _any_config(lex: str):
    """The tsquery for one word in every language it can be indexed in (Greek only for a word in Greek)."""
    q = func.to_tsquery("russian", literal(lex)).op("||")(func.to_tsquery("english", literal(lex)))
    return q.op("||")(func.to_tsquery("greek", literal(lex))) if GREEK.search(lex) else q


def _phrase_config(s: str) -> str:
    """The language a phrase is matched and hits are marked in: Greek for one in Greek, otherwise Russian."""
    return "greek" if GREEK.search(s) else "russian"


def _stop_words(db: DB, terms: list[str]) -> set[str]:
    """о, и, в, the, of …: words the index does not keep in that language. Searching for them only adds noise —
    as a prefix in the other language's index "о" matched октября, общества and every other о-word.
    All the query's words in one question."""
    if not terms:
        return set()
    return {t for t, in db.execute(text(
        "SELECT t FROM unnest(CAST(:t AS text[])) t "
        "WHERE numnode(to_tsquery('russian', t)) = 0 OR numnode(to_tsquery('english', t)) = 0"),
        {"t": [norm(term.lower()) for term in terms]})}


# Each word of a query costs a few database lookups (stop word, typo tolerance): words beyond these are ignored, so
# a pasted page of text cannot make one search run thousands of queries.
MAX_TERMS = 16
MAX_PHRASES = 4


def parse_query(q: str) -> list[tuple[str, str]]:
    """Returns [(op, term)] where op in AND, OR, NOT. Supports `-word` and `OR`/`ИЛИ`. At most MAX_TERMS terms."""
    out: list[tuple[str, str]] = []
    pending_or = False
    for raw in (q or "").split():
        if len(out) >= MAX_TERMS:
            break
        if raw.upper() in ("OR", "ИЛИ", "|"):
            pending_or = True
            continue
        neg = raw.startswith("-")
        for w in WORD_RE.findall(raw)[:MAX_TERMS - len(out)]:  # "a.b.c…" is many words in one token
            out.append(("NOT" if neg else ("OR" if pending_or and out else "AND"), w))
            pending_or = False
    return out


_QUOTED = re.compile(r'"([^"]*)"')


def split_quoted(q: str) -> tuple[list[list[str]], str]:
    """'"справка о доходах" 2023' -> ([[справка, о, доходах]], ' 2023'): the quoted phrases as word lists, and
    the rest of the query."""
    q = q or ""
    phrases = [w[:MAX_TERMS] for w in (WORD_RE.findall(norm(p)) for p in _QUOTED.findall(q)) if w][:MAX_PHRASES]
    return phrases, _QUOTED.sub(" ", q).replace('"', " ")


def exact_filters(q: str) -> list:
    """SQL conditions for the quoted phrases: exactly these words, in this order, next to each other (any
    punctuation or spacing between them, any letter case). The index only knows word stems, so the stored text
    is checked itself."""
    sep = f"[^{_W}]+"
    return [m.Document.search_text.op("~*")(literal(r"\m" + sep.join(re.escape(w) for w in words) + r"\M"))
            for words in split_quoted(q)[0]]


def exact_hit_filter(q: str):
    """For hit lines: None when the query has no quoted phrase, otherwise a test 'this line holds one of them'."""
    phrases = split_quoted(q)[0]
    if not phrases:
        return None
    sep = f"[^{_W}]+"
    pats = [re.compile(f"(?<![{_W}])" + sep.join(re.escape(w) for w in words) + f"(?![{_W}])", re.IGNORECASE)
            for words in phrases]
    return lambda hit: any(p.search(hit.replace("\x01", "").replace("\x02", "")) for p in pats)


def build_tsquery(db: DB, q: str):
    """(the tsquery documents must match, the words to mark, a tsquery matching any one of the words or quoted
    phrases searched for: the places on a page where some of them stand are hits too)."""
    phrases, q = split_quoted(q)
    expr, terms, wanted = _build_words_tsquery(db, q)
    for words in phrases:  # found through the index by stems; exact_filters then keeps the exact wording
        phrase = " ".join(words).lower()
        tq = (func.phraseto_tsquery(_phrase_config(phrase), literal(phrase)) if len(words) > 1 else
              _any_config(words[0].lower()))
        expr = tq if expr is None else expr.op("&&")(tq)
        terms += words
        wanted.append(tq)
    anyq = None
    for tq in wanted:
        anyq = tq if anyq is None else anyq.op("||")(tq)
    return expr, terms, anyq


def _build_words_tsquery(db: DB, q: str):
    parts = parse_query(q)
    stop = _stop_words(db, [term for _, term in parts])
    meaningful = [(op, term) for op, term in parts if norm(term.lower()) not in stop]
    if any(op != "NOT" for op, _ in meaningful):  # a query made only of such words is searched as typed
        parts = meaningful
    expr, wanted = None, []
    for op, term in parts:
        tq = _term_query(db, term)
        if op == "NOT":
            tq = func.tsquery_not(tq)  # the function behind the prefix !! operator
            expr = tq if expr is None else expr.op("&&")(tq)
            continue
        wanted.append(tq)
        if expr is None:
            expr = tq
        else:
            expr = expr.op("||" if op == "OR" else "&&")(tq)
    return expr, [t for op, t in parts if op != "NOT"], wanted


# Hit lines per part of a document (title, context, text; the whole phrase's places and then the others): the list
# shows about ten beside a card, and each one costs headline work
MAX_HITS = 10
# The title and context hit lines come from the first HL_CHARS characters of the search text (title, then metadata):
# only that slice is decompressed, the body after them is not read (its hits come from its pages; read whole, the
# search text of 20 long documents took 80 ms just to decompress)
HL_CHARS = 10_000
HL_OPTS = f"StartSel=\x01,StopSel=\x02,MaxFragments={MAX_HITS},MaxWords=16,MinWords=6,FragmentDelimiter=\x03"
# text hits: the first HIT_PAGES pages of a document holding the words (those with the whole phrase first), at most
# PAGE_HITS lines from each
HIT_PAGES = 4
PAGE_HITS = 3
PAGE_HL_OPTS = HL_OPTS.replace(f"MaxFragments={MAX_HITS}", f"MaxFragments={PAGE_HITS}")


def split_hits(hl: str | None) -> list[str]:
    """ts_headline output -> one single-line fragment per place the words occur (hits marked \\x01 … \\x02)."""
    return [" ".join(f.replace(ZWSP, "").split()) for f in (hl or "").split("\x03") if "\x01" in f]


def headlines_by_part(tsq, q: str = "") -> list:
    """Two headline columns, for the title and the metadata parts of search_text (see index_document), so every
    occurrence can say where it was found. When the query can be read as a phrase, two more columns follow with
    the places of the whole phrase (see merge_hits). The text's hits: page_hits."""
    head = func.left(func.coalesce(m.Document.search_text, ""), HL_CHARS)
    ptq = phrase_tsquery(q)
    cfg = _phrase_config(q)
    return [func.ts_headline(cfg, func.split_part(head, PART, n), tq, HL_OPTS)
            for tq in ([tsq] if ptq is None else [tsq, ptq]) for n in (1, 2)]


def page_hits(db: DB, doc_ids: list[int], anyq, q: str = "") -> dict[int, list[tuple[int, list[str], list[str]]]]:
    """document id -> [(page index, hit lines of the words, hit lines of the whole phrase)] for the first HIT_PAGES
    pages of each document holding any of the words (pages with the whole phrase first), in page order."""
    if not doc_ids or anyq is None:
        return {}
    ptq, cfg = phrase_tsquery(q), _phrase_config(q)
    sp = m.SearchPage.__table__
    docs = func.unnest(literal(doc_ids, ARRAY(Integer))).table_valued("id").render_derived(name="d")
    # each document's first pages holding the phrase, then those holding any of the words: read in page order
    # until HIT_PAGES are found, not all of a long document's pages
    found: dict[int, dict[int, bool]] = {}
    for tq, is_phrase in ([(ptq, True)] if ptq is not None else []) + [(anyq, False)]:
        first = (select(sp.c.document_id, sp.c.page_no).where(sp.c.document_id == docs.c.id, sp.c.vector.op("@@")(tq))
                 .order_by(sp.c.page_no).limit(HIT_PAGES).lateral())
        for doc, n in db.execute(select(first.c.document_id, first.c.page_no).select_from(docs).join(first, true())):
            found.setdefault(doc, {}).setdefault(n, is_phrase)
    keys = [(doc, n) for doc, pages in found.items() for n in sorted(pages, key=lambda n: (not pages[n], n))[:HIT_PAGES]]
    if not keys:
        return {}
    # the lines, only for those pages (the whole phrase's only where it is)
    words = func.ts_headline(cfg, sp.c.text, anyq, PAGE_HL_OPTS)
    whole = (case((sp.c.vector.op("@@")(ptq), func.ts_headline(cfg, sp.c.text, ptq, PAGE_HL_OPTS)), else_="")
             if ptq is not None else literal(""))
    out: dict[int, list] = {}
    for doc, n, w, p in db.execute(select(sp.c.document_id, sp.c.page_no, words, whole)
                                   .where(tuple_(sp.c.document_id, sp.c.page_no).in_(keys))
                                   .order_by(sp.c.document_id, sp.c.page_no)):
        out.setdefault(doc, []).append((n, split_hits(w), split_hits(p)))
    return out


def merge_hits(phrase_hits: list[str], loose_hits: list[str]) -> list[str]:
    """Whole-phrase places first, then the places where only some of the words stand, without repeating a place
    the phrase lines already show."""
    def core(h: str) -> str:  # from the first matched word to the last one
        return h[h.find("\x01"):h.rfind("\x02")].replace("\x01", "").replace("\x02", "")

    def plain(h: str) -> str:
        return h.replace("\x01", "").replace("\x02", "")

    cores = [core(h) for h in phrase_hits]
    # only a line that holds a whole phrase place is a repeat; a single word of the phrase elsewhere is not
    return phrase_hits + [h for h in loose_hits if not any(c in plain(h) for c in cores)]


def phrase_match(q: str):
    """SQL condition: the document contains the query's words next to each other, in this order (word forms and
    small words like "о" allowed for). None when the query is not a plain phrase (one word, OR, -word)."""
    tq = phrase_tsquery(q)
    return None if tq is None else m.Document.search_vector.op("@@")(tq)


def phrase_tsquery(q: str):
    if '"' in (q or ""):
        return None  # quoted phrases are strict already
    parts = parse_query(q)
    if len(parts) < 2 or any(op != "AND" for op, _ in parts):
        return None
    phrase = norm(" ".join(term for _, term in parts).lower())
    return func.phraseto_tsquery(_phrase_config(phrase), literal(phrase))


HIT_PARTS = ("title", "context")  # order of headlines_by_part


def rank(tsq):
    return func.ts_rank_cd(m.Document.search_vector, tsq)
