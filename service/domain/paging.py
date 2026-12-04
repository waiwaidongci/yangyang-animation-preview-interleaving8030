"""Paged preview delivery over a fixed, per-search candidate order.

The first delivery of a search fixes the complete interleaved candidate order
from the catalog and policy releases active at that moment. Later pages walk
that same order even after the catalog or policy has been released again.

A candidate removed by a later catalog release is permanently unavailable to
searches that started before that release, even if a still later release adds it
back: a re-listing is only visible to searches started afterwards. Every
delivered page is an immutable receipt, so an earlier receipt can always be
read back unchanged.

Retrying an issued page keeps the candidates that are still listed and refills
vacated positions, in the original order, with candidates that were never
issued; refills count as issued too. When no unused candidate remains, the page
is delivered short. A retry that observes no fresh removal returns the page as
last reconciled and therefore consumes no candidates. Reads and writes use the
caller transaction, so removals, refills and page deliveries take effect in
commit order.
"""
from hashlib import sha256
import json

from ..codec import encode
from ..errors import ServiceError
from . import catalog, decisions, policy, revisions

MAX_PAGE = 2**31 - 1
MAX_PAGE_SIZE = 100


def stored(value):
    return json.loads(value)


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS preview_search(
            search TEXT PRIMARY KEY,
            catalog_key TEXT NOT NULL,
            catalog_revision INTEGER NOT NULL,
            visitor TEXT NOT NULL,
            query_tokens TEXT NOT NULL,
            locale TEXT,
            cohort INTEGER NOT NULL,
            page_size INTEGER NOT NULL,
            click_window INTEGER NOT NULL,
            created INTEGER NOT NULL,
            candidate_count INTEGER NOT NULL,
            order_items TEXT NOT NULL,
            sources TEXT NOT NULL,
            last_page INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS preview_issue(
            sequence INTEGER PRIMARY KEY,
            search TEXT NOT NULL,
            candidate TEXT NOT NULL,
            page INTEGER NOT NULL,
            receipt TEXT NOT NULL,
            UNIQUE(search, candidate)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS preview_page(
            search TEXT NOT NULL,
            page INTEGER NOT NULL,
            version INTEGER NOT NULL,
            receipt TEXT NOT NULL UNIQUE,
            created INTEGER NOT NULL,
            body TEXT NOT NULL,
            PRIMARY KEY(search, page, version)
        )
    """)


def session(db, name):
    row = db.execute("SELECT * FROM preview_search WHERE search=?", (name,)).fetchone()
    if row is None:
        return None
    return {
        "search": row["search"], "key": row["catalog_key"],
        "catalog_revision": row["catalog_revision"], "visitor": row["visitor"],
        "query": tuple(stored(row["query_tokens"])), "locale": row["locale"],
        "cohort": row["cohort"], "page_size": row["page_size"],
        "click_window": row["click_window"], "created": row["created"],
        "candidate_count": row["candidate_count"],
        "order": stored(row["order_items"]),
        "sources": stored(row["sources"]),
        "last_page": row["last_page"],
    }


def issued(db, search):
    return {row[0] for row in db.execute(
        "SELECT candidate FROM preview_issue WHERE search=?", (search,))}


def latest_page(db, search, page):
    row = db.execute(
        """SELECT * FROM preview_page WHERE search=? AND page=?
           ORDER BY version DESC LIMIT 1""", (search, page),
    ).fetchone()
    if row is None:
        return None
    return {"version": row["version"], "receipt": row["receipt"],
            "created": row["created"], "body": stored(row["body"])}


def page_of_receipt(db, search, receipt):
    row = db.execute(
        "SELECT page FROM preview_page WHERE receipt=? AND search=?", (receipt, search),
    ).fetchone()
    if row is None:
        raise ServiceError(409, "page_unknown", "No such page belongs to this search")
    return row["page"]


def receipt_name(search, page, version):
    if page == 1 and version == 1:
        return search
    return "preview:" + sha256(f"{search}:{page}:{version}".encode()).hexdigest()[:24]


def reference_snapshot(reference):
    return revisions.Snapshot(reference["namespace"], reference["key"],
                              reference["revision"], reference["generation"],
                              reference["fingerprint"], {})


def delisted_for(db, row):
    return revisions.removed_after(
        db, "catalog", row["key"], row["sources"][0]["generation"],
        revisions.active_generation(db, "catalog", row["key"]),
    )


def available(db, row, delisted):
    seen = issued(db, row["search"])
    return [item["id"] for item in row["order"]
            if item["id"] not in seen and item["id"] not in delisted]


def team_map(row):
    return {item["id"]: item["team"] for item in row["order"]}


def slate(row, chosen):
    mapping = team_map(row)
    return [{"id": key, "team": mapping[key], "position": index + 1}
            for index, key in enumerate(chosen)]


def verify(db, row, data):
    if revisions.identifier(data["key"]) != row["key"]:
        raise ServiceError(409, "search_changed", "Search identifier binds a different catalog")
    if revisions.identifier(data["visitor"]) != row["visitor"]:
        raise ServiceError(409, "search_changed", "Search identifier binds a different visitor")
    if data.get("locale") != row["locale"]:
        raise ServiceError(409, "search_changed", "Search identifier binds a different locale")
    if data.get("page_size") is not None:
        if revisions.number(data["page_size"], 1, MAX_PAGE_SIZE) != row["page_size"]:
            raise ServiceError(409, "search_changed", "Search identifier binds a different page size")
    listing = revisions.load(db, "catalog", row["key"], row["catalog_revision"])
    if tuple(catalog.expand(data["query"], listing.content["aliases"])) != row["query"]:
        raise ServiceError(409, "search_changed", "Search identifier binds a different query")


def start(db, data):
    name = revisions.identifier(data["decision"])
    key = revisions.identifier(data["key"])
    visitor = revisions.identifier(data["visitor"])
    listing = revisions.load(db, "catalog", key)
    current = revisions.load(db, "policy", key)
    when = revisions.number(data["time"])
    query = catalog.expand(data["query"], listing.content["aliases"])
    if not query:
        raise ValueError("An empty animation query cannot enter an interleaving experiment")
    rules = current.content
    size = revisions.number(data.get("page_size", rules["depth"]), 1, MAX_PAGE_SIZE)
    eligible = catalog.qualified(listing, when, data.get("locale"))
    votes = policy.alternatives(eligible, query, rules)
    cohort = sha256(f"{visitor}:{current.generation}".encode()).digest()[0] % 2
    order = policy.draft(cohort, votes, len(votes[0]) + len(votes[1]))
    db.execute(
        "INSERT INTO preview_search VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (name, key, listing.revision, visitor, encode(list(query)), data.get("locale"),
         cohort, size, rules["click_window"], when, len(votes[0]), encode(order),
         encode([listing.reference(), current.reference()]), 0),
    )
    return session(db, name)


def requested_page(db, row, data):
    if data.get("after") is not None:
        if not isinstance(data["after"], str):
            raise ValueError("Use a page receipt as the continuation cursor")
        return page_of_receipt(db, row["search"], revisions.identifier(data["after"])) + 1
    if data.get("page") is not None:
        return revisions.number(data["page"], 1, MAX_PAGE)
    # Without a cursor, repeat the initial delivery so a retried first request
    # cannot silently consume the next page of candidates.
    return 1


def page_body(row, page, entries, created, has_more):
    return {
        "ranking": entries, "query": list(row["query"]),
        "candidate_count": row["candidate_count"],
        "deadline": created + row["click_window"],
        "visitor": row["visitor"],
        "eligibility": "sample" if entries else "empty",
        "search": row["search"], "page": page, "page_size": row["page_size"],
        "has_more": has_more, "next_page": page + 1 if has_more else None,
    }


def publish(db, row, page, version, entries, created, insertions, has_more):
    receipt = receipt_name(row["search"], page, version)
    body = page_body(row, page, entries, created, has_more) | {"receipt": receipt}
    db.execute(
        "INSERT INTO preview_page VALUES (?,?,?,?,?,?)",
        (row["search"], page, version, receipt, created, encode(body)),
    )
    for candidate in insertions:
        db.execute(
            "INSERT INTO preview_issue(search,candidate,page,receipt) VALUES (?,?,?,?)",
            (row["search"], candidate, page, receipt),
        )
    db.execute("UPDATE preview_search SET last_page=? WHERE search=?",
               (max(row["last_page"], page), row["search"]),
    )
    snapshots = [reference_snapshot(item) for item in row["sources"]]
    request = {"decision": receipt, "search": row["search"], "page": page, "version": version}
    return decisions.commit(db, row["key"], created, request, snapshots, body)


def deliver(db, data):
    name = revisions.identifier(data["decision"])
    row = session(db, name)
    if row is None:
        if data.get("after") is not None:
            raise ServiceError(409, "page_out_of_order", "A new search starts at page 1")
        if data.get("page") is not None and revisions.number(data["page"], 1, MAX_PAGE) != 1:
            raise ServiceError(409, "page_out_of_order", "A new search starts at page 1")
        row = start(db, data)
    else:
        verify(db, row, data)
    page = requested_page(db, row, data)
    if page > row["last_page"] + 1:
        raise ServiceError(409, "page_out_of_order", "Continue a search one page at a time")
    delisted = delisted_for(db, row)
    if page <= row["last_page"]:
        return retry(db, row, page, delisted, data)
    return advance(db, row, page, delisted, data)


def advance(db, row, page, delisted, data):
    when = revisions.number(data["time"])
    pool = available(db, row, delisted)
    chosen = pool[:row["page_size"]]
    has_more = len(pool) > len(chosen)
    return publish(db, row, page, 1, slate(row, chosen), when, chosen, has_more)


def retry(db, row, page, delisted, data):
    latest = latest_page(db, row["search"], page)
    removed = [entry for entry in latest["body"]["ranking"] if entry["id"] in delisted]
    if not removed:
        return decisions.out(db, latest["receipt"], False)
    when = revisions.number(data["time"])
    pool = iter(available(db, row, delisted))
    mapping = team_map(row)
    entries = []
    insertions = []
    for entry in latest["body"]["ranking"]:
        if entry["id"] in delisted:
            replacement = next(pool, None)
            if replacement is None:
                continue
            insertions.append(replacement)
            entries.append({"id": replacement, "team": mapping[replacement],
                            "position": len(entries) + 1})
        else:
            entries.append({"id": entry["id"], "team": entry["team"],
                            "position": len(entries) + 1})
    has_more = any(True for _ in pool)
    return publish(db, row, page, latest["version"] + 1, entries, when,
                   insertions, has_more)


def read_page(db, data):
    receipt = revisions.identifier(data["receipt"])
    row = db.execute("SELECT body FROM preview_page WHERE receipt=?", (receipt,)).fetchone()
    if row is None:
        raise ServiceError(404, "page_missing", "No page has been delivered with this receipt")
    return stored(row["body"])
