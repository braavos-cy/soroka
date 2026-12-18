"""Search behind an interface: PostgreSQL FTS (russian + english snowball stemming, greek for text in Greek) + pg_trgm
typo tolerance.
Russian morphology: the russian snowball stemmer maps договор/договора/договору to one lexeme.
ё/е: normalized to е on both index and query side. Prefix search: every term is also a prefix (:*)."""
import bisect
import re

from sqlalchemy import func, literal, text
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
    """Adds to every hit where exactly it is, so the UI can open that place:
    text -> page (index in the current version), context -> field (see document_meta_parts).
    locators: one dict per document kept across calls, so its text is prepared once, not once per call."""
    if not hits:
        return []
    if where == "title":
        return [{"where": "title", "text": h} for h in hits]
    locators = {} if locators is None else locators
    if where not in locators:
        locators[where] = _Locator(list(enumerate((doc.content or "")[:MAX_BODY].split("\f"))) if where == "text"
                                   else document_meta_parts(doc))
    loc = locators[where]
    loc.cursor = 0  # each call's hits are in text order on their own
    if where == "text":
        return [{"where": "text", "text": h, "page": loc.find(h)} for h in hits]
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
    locked for long)."""
    from .db import SessionLocal
    for i in range(0, len(doc_ids), REINDEX_BATCH):
        with SessionLocal() as db:
            index_documents(db, db.query(m.Document).filter(m.Document.id.in_(doc_ids[i:i + REINDEX_BATCH])).all())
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
    phrases, q = split_quoted(q)
    expr, terms = _build_words_tsquery(db, q)
    for words in phrases:  # found through the index by stems; exact_filters then keeps the exact wording
        phrase = " ".join(words).lower()
        tq = (func.phraseto_tsquery(_phrase_config(phrase), literal(phrase)) if len(words) > 1 else
              _any_config(words[0].lower()))
        expr = tq if expr is None else expr.op("&&")(tq)
        terms += words
    return expr, terms


def _build_words_tsquery(db: DB, q: str):
    parts = parse_query(q)
    stop = _stop_words(db, [term for _, term in parts])
    meaningful = [(op, term) for op, term in parts if norm(term.lower()) not in stop]
    if any(op != "NOT" for op, _ in meaningful):  # a query made only of such words is searched as typed
        parts = meaningful
    expr = None
    for op, term in parts:
        tq = _term_query(db, term)
        if op == "NOT":
            tq = func.tsquery_not(tq)  # the function behind the prefix !! operator
            expr = tq if expr is None else expr.op("&&")(tq)
        elif expr is None:
            expr = tq
        else:
            expr = expr.op("||" if op == "OR" else "&&")(tq)
    return expr, [t for op, t in parts if op != "NOT"]


# Hit lines per part of a document: the list shows about ten beside a card, and each one costs headline work
MAX_HITS = 10
# Hit lines come from the start of a long text only: ts_headline reads all it is given, and ranking puts the longest
# documents first (60 of them with up to 400k characters each took seconds). A document whose words stand only
# further on is still found and listed, with fewer hit lines.
HL_CHARS = 30_000
HL_OPTS = f"StartSel=\x01,StopSel=\x02,MaxFragments={MAX_HITS},MaxWords=16,MinWords=6,FragmentDelimiter=\x03"


def split_hits(hl: str | None) -> list[str]:
    """ts_headline output -> one single-line fragment per place the words occur (hits marked \\x01 … \\x02)."""
    return [" ".join(f.replace(ZWSP, "").split()) for f in (hl or "").split("\x03") if "\x01" in f]


def headlines_by_part(tsq, q: str = "") -> list:
    """Three headline columns, one per part of search_text (title, meta, body — see index_document), so every
    occurrence can say where it was found. When the query can be read as a phrase, three more columns follow with
    the places of the whole phrase (see merge_hits)."""
    st = func.coalesce(m.Document.search_text, "")
    ptq = phrase_tsquery(q)
    cfg = _phrase_config(q)
    return [func.ts_headline(cfg, func.left(func.split_part(st, PART, n), HL_CHARS), tq, HL_OPTS)
            for tq in ([tsq] if ptq is None else [tsq, ptq]) for n in (1, 2, 3)]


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


HIT_PARTS = ("title", "context", "text")  # order of headlines_by_part


def rank(tsq):
    return func.ts_rank_cd(m.Document.search_vector, tsq)
