"""Lottery score checking (抽签查谱) for the reading-room pending review entry.

A librarian circles the pending receipts (阅览凭条) of one score set at the
current edition and fixes the cylinder shape: ``ticket_count`` tickets (签),
each carrying ``slots_per_ticket`` distinct receipts.  Every receipt must occupy
the same number of tickets so that renumbering or moving a receipt between
cabinets never changes its chance of being drawn.

The curator brings at least one old error book (旧错册) whose marked receipts
were once copied wrong together.  A ticket *misses* a book when it contains none
of the book's marked receipts: if the old errors recur, that ticket would not
surface a single wrong score.  The curator caps the miss count of every book with
one common limit; the runner caps how many tickets span more than one cabinet.

The allocator exhaustively enumerates every balanced ticket multiset inside the
small bounded space (at most 8 tickets, 2–6 receipts, 1–3 slots, 6 books) and
returns the economical choice together with the Pareto frontier of
``(cross_cabinet_tickets, worst_book_misses)``.

After configuration the lifecycle is:

* ``draw-lottery-ticket`` — uniform draw of one ticket number;
* ``read-lottery-ticket`` / ``read-lottery-cylinder`` — operator readback;
* ``submit-review-return`` — one 回条 per checked position, business-deduplicated
  by return id (a second, different answer for the same slip is rejected);
* ``read-lottery-draw`` — the round report, whose wrong-score count is only
  published once every position of the drawn ticket has a return;
* ``publish-lottery-score-version`` — register a new score edition with readings;
* ``pending-review-queue`` — current-version queue, crediting a lottery return
  only when the reading stayed identical on every edition from the issue edition
  to the current one (a transient change that was later reverted still blocks
  credit);
* ``record-manual-review`` — existing current-edition manual reviews stay valid.

A reading (读法) is the tuple of conclusion plus score position, pitch meaning,
translated name and braille notation.  Catalog number and attribution are
evidence only and never participate in reading identity.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import secrets
import sqlite3
from typing import Any, Iterable

from ..codec import encode, payload_hash
from ..errors import ServiceError

# Bounds fixed by the service contract.
MAX_TICKETS = 8
MIN_RECEIPTS = 2
MAX_RECEIPTS = 6
MIN_SLOTS = 1
MAX_SLOTS = 3
MAX_BOOKS = 6
MAX_LABEL = 128
MAX_TEXT = 300

VERDICT_ERROR = "error"
VERDICT_CORRECT = "correct"
_VERDICT_ALIASES = {
    "error": VERDICT_ERROR,
    "wrong": VERDICT_ERROR,
    "wrong_score": VERDICT_ERROR,
    "incorrect": VERDICT_ERROR,
    "faulty": VERDICT_ERROR,
    "有错": VERDICT_ERROR,
    "错": VERDICT_ERROR,
    "错误": VERDICT_ERROR,
    "抄错": VERDICT_ERROR,
    "no_error": VERDICT_CORRECT,
    "correct": VERDICT_CORRECT,
    "ok": VERDICT_CORRECT,
    "clear": VERDICT_CORRECT,
    "无错": VERDICT_CORRECT,
    "对": VERDICT_CORRECT,
    "正确": VERDICT_CORRECT,
    "无误": VERDICT_CORRECT,
}

_READING_FIELDS = (
    ("verdict", ("verdict", "conclusion", "answer", "result", "结论", "判定")),
    ("position", ("position", "score_position", "location", "measure", "谱位", "位置")),
    ("meaning", ("meaning", "pitch_meaning", "semantic", "musical_meaning", "音义", "含义")),
    ("translation", ("translation", "translated_name", "translated", "译名", "译名", "名称翻译")),
    ("braille", ("braille", "braille_notation", "braille_cells", "braille_writing",
                 "braille_code", "盲文写法", "盲文")),
)
_EVIDENCE_FIELDS = ("catalog_no", "catalog_number", "collection_number", "catalog",
                    "馆藏编号", "attribution", "author", "signature", "署名", "作者")


class AllocationInfeasible(Exception):
    """No balanced allocation satisfies both operational limits."""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


# ---------------------------------------------------------------------------
# Input normalization
# ---------------------------------------------------------------------------

def _first(data: dict, keys: Iterable[str], default=None):
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _label(value: Any, field: str, *, required: bool = True, max_len: int = MAX_LABEL) -> str | None:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a non-empty identifier")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        if required:
            raise ValueError(f"{field} must be a string identifier")
        return None
    value = value.strip()
    if not value:
        if required:
            raise ValueError(f"{field} must be a non-empty identifier")
        return None
    if len(value) > max_len or any(ord(ch) < 0x20 for ch in value):
        raise ValueError(f"{field} must contain at most {max_len} printable characters")
    return value


def _integer(value: Any, field: str, low: int, high: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer between {low} and {high}")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        number = int(value.strip())
    else:
        raise ValueError(f"{field} must be an integer between {low} and {high}")
    if not low <= number <= high:
        raise ValueError(f"{field} must be an integer between {low} and {high}")
    return number


def _verdict(value: Any, *, default: str | None = None) -> str | None:
    if value is None:
        return default
    if isinstance(value, bool):
        return VERDICT_ERROR if value else VERDICT_CORRECT
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return VERDICT_ERROR if value else VERDICT_CORRECT
    if not isinstance(value, str):
        raise ValueError("verdict must be error or correct")
    key = value.strip().lower()
    if key in _VERDICT_ALIASES:
        return _VERDICT_ALIASES[key]
    if key in ("1", "true", "yes"):
        return VERDICT_ERROR
    if key in ("0", "false", "no"):
        return VERDICT_CORRECT
    raise ValueError(f"unknown verification conclusion: {value!r}")


def normalize_reading(raw: Any, top: dict | None = None) -> dict:
    """Return the canonical reading dict.

    The fingerprint covers conclusion + 谱位 + 音义 + 译名 + 盲文写法 only.
    Catalog number and attribution are kept as evidence but never affect it.
    """
    top = top or {}
    source = raw if isinstance(raw, dict) else {}
    reading: dict[str, str] = {}
    for canonical, aliases in _READING_FIELDS:
        value = _first(source, aliases, None)
        if value is None:
            value = _first(top, aliases, None)
        if canonical == "verdict":
            reading[canonical] = _verdict(value, default=VERDICT_CORRECT)
        else:
            if value is None:
                value = ""
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                value = str(value)
            if not isinstance(value, str):
                value = str(value)
            reading[canonical] = value.strip()[:MAX_TEXT]
    evidence = {}
    for key in _EVIDENCE_FIELDS:
        value = source.get(key, top.get(key))
        if value is not None:
            evidence[key] = value if isinstance(value, str) else str(value)
    return {"reading": reading, "fingerprint": reading_fingerprint(reading), "evidence": evidence}


def reading_fingerprint(reading: dict) -> str:
    return payload_hash([reading["verdict"], reading["position"], reading["meaning"],
                         reading["translation"], reading["braille"]])


def _normalize_receipts(raw: Any) -> list[dict]:
    if not isinstance(raw, list) or not MIN_RECEIPTS <= len(raw) <= MAX_RECEIPTS:
        raise ValueError(f"receipts must circle {MIN_RECEIPTS}–{MAX_RECEIPTS} slips")
    receipts: list[dict] = []
    seen = set()
    for index, item in enumerate(raw, 1):
        if isinstance(item, str):
            receipt_id, cabinet = item, "default"
        elif isinstance(item, dict):
            receipt_id = _first(item, ("receipt", "receipt_id", "receipt_no", "receipt_code",
                                       "code", "number", "no", "id", "凭条", "编号"))
            cabinet = _first(item, ("cabinet", "cabinet_id", "cabinet_name", "cabinet_no",
                                    "location", "shelf", "case", "柜子", "柜")) or "default"
            cabinet = _label(cabinet, f"receipt {index} cabinet", max_len=64) or "default"
        elif isinstance(item, (list, tuple)) and len(item) >= 1:
            receipt_id = item[0]
            cabinet = item[1] if len(item) > 1 else "default"
        else:
            raise ValueError(f"receipt {index} must be an object with an id and cabinet")
        receipt_id = _label(receipt_id, f"receipt {index} id")
        if receipt_id in seen:
            raise ValueError(f"duplicate circled receipt: {receipt_id}")
        seen.add(receipt_id)
        receipts.append({"receipt": receipt_id, "cabinet": cabinet})
    return receipts


def _normalize_books(raw: Any, receipts: list[dict]) -> list[dict]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_BOOKS:
        raise ValueError(f"error books must contain 1–{MAX_BOOKS} reference volumes")
    ids = [item["receipt"] for item in receipts]
    index = {rid: i for i, rid in enumerate(ids)}
    books: list[dict] = []
    names = set()
    for position, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"error book {position} must be an object")
        name = _label(_first(item, ("name", "book", "book_name", "title", "volume", "册名", "错册名")),
                      f"error book {position} name")
        if name in names:
            raise ValueError(f"duplicate error book name: {name}")
        names.add(name)
        marked_raw = _first(item, ("receipts", "marked", "marked_receipts", "marks", "ids",
                                   "items", "members", "凭条", "标注"))
        if not isinstance(marked_raw, list) or not marked_raw:
            raise ValueError(f"error book {name} must mark at least one receipt")
        marked = []
        for member in marked_raw:
            member_id = _label(member, f"error book {name} receipt")
            if member_id not in index:
                raise ValueError(f"error book {name} marks receipt {member_id} outside the circled set")
            if member_id not in marked:
                marked.append(member_id)
        # Canonical order follows the circled list so digests and numbering are stable.
        marked.sort(key=lambda rid: index[rid])
        books.append({"name": name, "receipts": marked})
    return books


def normalize_config(data: dict) -> dict:
    """Validate the configure action input and return the normalized plan request."""
    if not isinstance(data, dict):
        raise ValueError("action input must be a JSON object")
    cylinder = _label(_first(data, ("cylinder", "cylinder_id", "cylinder_no", "cylinder_number",
                                    "barrel", "tube", "筒号", "筒")), "cylinder", required=False)
    score_set = _label(_first(data, ("score_set", "score_set_id", "collection", "collection_id",
                                     "score_collection", "repertoire", "谱集", "谱集编号")),
                       "score_set")
    version = _label(_first(data, ("version", "edition", "issued_version", "score_version",
                                   "issue_version", "谱版", "版本"), default="v1"),
                     "version", max_len=64) or "v1"
    receipts = _normalize_receipts(data.get("receipts")
                                   if data.get("receipts") is not None
                                   else _first(data, ("slips", "items", "receipt_list", "凭条")))
    m = len(receipts)
    n = _integer(_first(data, ("ticket_count", "tickets", "ticket_total", "ticket_number",
                               "count", "签数", "支数"), default=4),
                 "ticket_count", 1, MAX_TICKETS)
    k = _integer(_first(data, ("slots_per_ticket", "slots", "per_ticket", "receipts_per_ticket",
                               "cards_per_ticket", "每支签查几张", "每签张数"), default=1),
                 "slots_per_ticket", MIN_SLOTS, MAX_SLOTS)
    if k > m:
        raise ValueError("slots_per_ticket must not exceed the number of circled receipts")
    if (n * k) % m != 0:
        raise ValueError(
            f"equal receipt occupancy is impossible: {n} tickets × {k} slots = {n * k} positions "
            f"cannot be shared equally by {m} receipts (each receipt would occupy {n * k / m:g} tickets)")
    books = _normalize_books(_first(data, ("books", "error_books", "mistake_books", "old_books",
                                           "错册", "旧错册", "reference_books")), receipts)
    # Limits count tickets in one cylinder, so the service-wide cylinder bound is
    # the validation ceiling; a value above this cylinder's n simply never binds.
    miss_limit = _integer(_first(data, ("miss_limit", "max_missed", "max_missed_tickets",
                                        "max_missed_tickets_per_book", "max_miss_per_book",
                                        "missed_limit", "miss_tolerance", "max_misses",
                                        "max_leaks", "漏签上限", "容忍漏签数", "漏签数上限"),
                                  default=n),
                          "miss_limit", 0, MAX_TICKETS)
    cross_limit = _integer(_first(data, ("cross_limit", "max_cross_cabinet",
                                        "max_cross_cabinet_tickets", "cross_cabinet_limit",
                                        "cross_cabinet_max", "max_cross", "cross_ticket_limit",
                                        "跨柜限额", "跨柜上限", "跨柜签上限"),
                                  default=n),
                           "cross_limit", 0, MAX_TICKETS)
    preference = str(_first(data, ("preference", "optimize", "objective", "selection", "偏好"),
                            default="cross_first")).strip().lower()
    preference = {"cross": "cross_first", "cross_first": "cross_first",
                  "cross-cabinet-first": "cross_first", "runner": "cross_first",
                  "miss": "miss_first", "miss_first": "miss_first",
                  "detection": "miss_first", "curator": "miss_first"}.get(preference, preference)
    if preference not in ("cross_first", "miss_first"):
        raise ValueError("preference must be cross_first or miss_first")
    initial_readings = _normalize_readings_input(data.get("readings")
                                                 if data.get("readings") is not None
                                                 else _first(data, ("version_readings", "reading_map")))
    digest_payload = {"score_set": score_set, "version": version,
                      "receipts": receipts, "ticket_count": n, "slots_per_ticket": k,
                      "books": books, "miss_limit": miss_limit,
                      "cross_limit": cross_limit, "preference": preference}
    return {"cylinder": cylinder, "score_set": score_set, "version": version,
            "receipts": receipts, "ticket_count": n, "slots_per_ticket": k,
            "books": books, "miss_limit": miss_limit, "cross_limit": cross_limit,
            "preference": preference, "initial_readings": initial_readings,
            "digest": payload_hash(digest_payload), "digest_payload": digest_payload}


def _normalize_readings_input(raw: Any) -> dict[str, dict]:
    """Normalize a readings list or receipt->reading map into receipt -> reading."""
    if raw is None:
        return {}
    result: dict[str, dict] = {}
    if isinstance(raw, dict):
        for receipt_id, reading in raw.items():
            rid = _label(receipt_id, "reading receipt id")
            normalized = normalize_reading(reading if isinstance(reading, dict) else {})
            result[rid] = normalized
    elif isinstance(raw, list):
        for index, item in enumerate(raw, 1):
            if not isinstance(item, dict):
                raise ValueError(f"reading {index} must be an object")
            rid = _label(_first(item, ("receipt", "receipt_id", "receipt_no", "id", "凭条", "编号")),
                         f"reading {index} receipt")
            result[rid] = normalize_reading(item)
    else:
        raise ValueError("readings must be a list or an object keyed by receipt id")
    return result


# ---------------------------------------------------------------------------
# Pure allocation engine
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Ticket:
    number: int
    receipts: tuple[str, ...]
    cabinets: tuple[str, ...]
    cross_cabinet: bool

    def view(self) -> dict:
        return {
            "ticket_no": self.number, "ticket_number": self.number,
            "ticket": self.number, "no": self.number,
            "lot_no": self.number, "index": self.number,
            "receipts": list(self.receipts), "receipt_ids": list(self.receipts),
            "items": list(self.receipts),
            "cabinets": list(self.cabinets), "cabinet_names": list(self.cabinets),
            "positions": [{"slot": i + 1, "position": i + 1, "receipt": rid,
                           "receipt_id": rid, "cabinet": cab}
                          for i, (rid, cab) in enumerate(zip(self.receipts, self.cabinets))],
            "cross_cabinet": self.cross_cabinet, "cross": self.cross_cabinet,
            "cabinet_count": len(set(self.cabinets)),
        }


def _point_metrics(tickets: list[Ticket], books: list[dict]) -> dict:
    book_misses: dict[str, list[int]] = {book["name"]: [] for book in books}
    for ticket in tickets:
        present = set(ticket.receipts)
        for book in books:
            if present.isdisjoint(book["receipts"]):
                book_misses[book["name"]].append(ticket.number)
    counts = {name: len(numbers) for name, numbers in book_misses.items()}
    cross_tickets = [t.number for t in tickets if t.cross_cabinet]
    return {"book_misses": book_misses, "book_miss_counts": counts,
            "cross_tickets": cross_tickets, "cross_count": len(cross_tickets),
            "worst_miss": max(counts.values(), default=0),
            "hardest_books": sorted(name for name, count in counts.items()
                                    if count == max(counts.values(), default=0))}


def enumerate_plans(receipts: list[dict], n: int, k: int, books: list[dict],
                    miss_limit: int, cross_limit: int, preference: str = "cross_first"):
    """Exhaustively enumerate balanced ticket multisets satisfying both caps.

    Returns ``(chosen_tickets, pareto_points)`` where each Pareto point is
    ``{"metrics": ..., "tickets": [Ticket, ...]}``.  Ticket numbers are assigned
    in canonical ticket-type order, which makes the winner deterministic.
    """
    from itertools import combinations

    m = len(receipts)
    if (n * k) % m:
        raise ValueError("equal receipt occupancy is impossible for these counts")
    target_degree = n * k // m
    receipt_ids = [item["receipt"] for item in receipts]
    cabinets = [item["cabinet"] for item in receipts]
    book_members = [set(book["receipts"]) for book in books]

    types = list(combinations(range(m), k))
    type_receipts = [tuple(receipt_ids[i] for i in combo) for combo in types]
    type_cabinets = [tuple(cabinets[i] for i in combo) for combo in types]
    type_cross = [len(set(cabs)) > 1 for cabs in type_cabinets]
    type_miss = [tuple(1 if set(recs).isdisjoint(members) else 0 for members in book_members)
                 for recs in type_receipts]
    t_count = len(types)

    multiplicities = [0] * t_count
    degrees = [0] * m
    best_key = None
    best_mult = None
    # objective pair -> best canonical key/multiplicity for that pair
    pair_best: dict[tuple[int, int], tuple[tuple, list[int]]] = {}

    def objective_key(x_count: int, miss_counts: list[int], expanded: tuple[int, ...]):
        worst = max(miss_counts, default=0)
        if preference == "miss_first":
            return (worst, x_count, expanded)
        return (x_count, worst, expanded)

    def dfs(type_index: int, assigned: int, x_count: int, miss_counts: list[int]):
        nonlocal best_key, best_mult
        remaining = n - assigned
        if x_count > cross_limit or any(value > miss_limit for value in miss_counts):
            return
        # Every still-unassigned ticket can give a receipt at most one slot.
        for r in range(m):
            if degrees[r] > target_degree or degrees[r] + remaining < target_degree:
                return
        if type_index == t_count:
            if assigned != n or any(value != target_degree for value in degrees):
                return
            expanded = tuple(ti for ti, count in enumerate(multiplicities) for _ in range(count))
            key = objective_key(x_count, miss_counts, expanded)
            pair = (x_count, max(miss_counts, default=0))
            incumbent = pair_best.get(pair)
            if incumbent is None or key < incumbent[0]:
                pair_best[pair] = (key, list(multiplicities))
            if best_key is None or key < best_key:
                best_key = key
                best_mult = list(multiplicities)
            return

        combo = types[type_index]
        max_by_degree = min(target_degree - degrees[r] for r in combo)
        max_choice = min(n - assigned, max_by_degree)
        # Descending multiplicity finds good winners early; completeness is unchanged.
        for chosen in range(max_choice, -1, -1):
            for r in combo:
                degrees[r] += chosen
            multiplicities[type_index] = chosen
            dfs(type_index + 1, assigned + chosen,
                x_count + (chosen if type_cross[type_index] else 0),
                [miss_counts[b] + chosen * type_miss[type_index][b] for b in range(len(books))])
            for r in combo:
                degrees[r] -= chosen
            multiplicities[type_index] = 0

    dfs(0, 0, 0, [0] * len(books))

    if best_mult is None:
        raise AllocationInfeasible(
            f"No allocation of {n} tickets with {k} receipts each satisfies "
            f"miss_limit={miss_limit} per book and cross_cabinet_limit={cross_limit}",
            details={"ticket_count": n, "slots_per_ticket": k, "receipt_count": m,
                     "miss_limit": miss_limit, "cross_limit": cross_limit,
                     "books": [book["name"] for book in books]})

    def materialize(mult: list[int]) -> list[Ticket]:
        tickets: list[Ticket] = []
        number = 1
        for ti, count in enumerate(mult):
            for _ in range(count):
                tickets.append(Ticket(number, type_receipts[ti], type_cabinets[ti], type_cross[ti]))
                number += 1
        return tickets

    chosen = materialize(best_mult)

    # Pareto frontier over the feasible objective pairs (one canonical rep each).
    points = []
    for (x_count, worst), (key, mult) in pair_best.items():
        tickets = materialize(mult)
        points.append({"metrics": _point_metrics(tickets, books), "tickets": tickets})
    points.sort(key=lambda point: (point["metrics"]["cross_count"], point["metrics"]["worst_miss"]))
    frontier = []
    running_best_miss = n + 1
    for point in points:
        worst = point["metrics"]["worst_miss"]
        if worst < running_best_miss:
            frontier.append(point)
            running_best_miss = worst
    return chosen, frontier


def plan_payload(receipts: list[dict], n: int, k: int, books: list[dict],
                 miss_limit: int, cross_limit: int, preference: str) -> dict:
    chosen, frontier = enumerate_plans(receipts, n, k, books, miss_limit, cross_limit, preference)
    metrics = _point_metrics(chosen, books)
    metrics["occurrences_per_receipt"] = n * k // len(receipts)
    frontier_payload = []
    for point in frontier:
        frontier_payload.append({**point["metrics"],
                                 "tickets": [ticket.view() for ticket in point["tickets"]]})
    return {"tickets": [ticket.view() for ticket in chosen], "metrics": metrics,
            "frontier": frontier_payload, "preference": preference}


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS lottery_cylinder(
        cylinder_id TEXT PRIMARY KEY,
        score_set TEXT NOT NULL,
        issued_version TEXT NOT NULL,
        issued_generation INTEGER NOT NULL,
        config_digest TEXT NOT NULL,
        receipts_json TEXT NOT NULL,
        ticket_count INTEGER NOT NULL,
        slots_per_ticket INTEGER NOT NULL,
        miss_limit INTEGER NOT NULL,
        cross_limit INTEGER NOT NULL,
        preference TEXT NOT NULL,
        books_json TEXT NOT NULL,
        tickets_json TEXT NOT NULL,
        metrics_json TEXT NOT NULL,
        frontier_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS lottery_queue_receipt(
        score_set TEXT NOT NULL,
        receipt_id TEXT NOT NULL,
        cabinet TEXT NOT NULL,
        cylinder_id TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(score_set, receipt_id)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS lottery_score_version(
        score_set TEXT NOT NULL,
        version TEXT NOT NULL,
        generation INTEGER NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(score_set, version),
        UNIQUE(score_set, generation)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS lottery_receipt_reading(
        score_set TEXT NOT NULL,
        version TEXT NOT NULL,
        generation INTEGER NOT NULL,
        receipt_id TEXT NOT NULL,
        verdict TEXT NOT NULL,
        position TEXT NOT NULL,
        meaning TEXT NOT NULL,
        translation TEXT NOT NULL,
        braille TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        PRIMARY KEY(score_set, version, receipt_id)
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS lottery_reading_generation '
               'ON lottery_receipt_reading(score_set, receipt_id, generation)')
    db.execute('''CREATE TABLE IF NOT EXISTS lottery_draw(
        draw_id TEXT PRIMARY KEY,
        cylinder_id TEXT NOT NULL REFERENCES lottery_cylinder(cylinder_id),
        ticket_no INTEGER NOT NULL,
        sequence INTEGER NOT NULL,
        operator TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(cylinder_id, sequence)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS lottery_return(
        return_id TEXT PRIMARY KEY,
        cylinder_id TEXT NOT NULL REFERENCES lottery_cylinder(cylinder_id),
        draw_id TEXT,
        scope_key TEXT NOT NULL,
        ticket_no INTEGER NOT NULL,
        receipt_id TEXT NOT NULL,
        examiner TEXT,
        checked_version TEXT NOT NULL,
        verdict TEXT NOT NULL,
        position TEXT NOT NULL,
        meaning TEXT NOT NULL,
        translation TEXT NOT NULL,
        braille TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        reading_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(cylinder_id, scope_key, ticket_no, receipt_id)
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS lottery_return_scope '
               'ON lottery_return(cylinder_id, scope_key, ticket_no)')
    db.execute('''CREATE TABLE IF NOT EXISTS lottery_manual_review(
        score_set TEXT NOT NULL,
        receipt_id TEXT NOT NULL,
        version TEXT NOT NULL,
        generation INTEGER NOT NULL,
        examiner TEXT NOT NULL,
        verdict TEXT,
        reading_json TEXT NOT NULL DEFAULT '{}',
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(score_set, receipt_id, version)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS lottery_credit(
        return_id TEXT PRIMARY KEY,
        score_set TEXT NOT NULL,
        receipt_id TEXT NOT NULL,
        cylinder_id TEXT NOT NULL,
        draw_id TEXT,
        ticket_no INTEGER NOT NULL,
        issued_generation INTEGER NOT NULL,
        current_generation INTEGER NOT NULL,
        fingerprint TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        detail_json TEXT NOT NULL DEFAULT '{}',
        evaluated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')


def head_generation(db, score_set: str) -> int:
    return db.execute("SELECT COALESCE(MAX(generation), 0) FROM lottery_score_version "
                      "WHERE score_set=?", (score_set,)).fetchone()[0]


def get_cylinder_row(db, cylinder_id: str):
    row = db.execute("SELECT * FROM lottery_cylinder WHERE cylinder_id=?", (cylinder_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "cylinder_missing", f"Lottery cylinder {cylinder_id} was not found")
    return row


def _cylinder_id(data: dict, *, required: bool = True) -> str | None:
    return _label(_first(data, ("cylinder", "cylinder_id", "cylinder_no", "cylinder_number",
                                "barrel", "tube", "筒号", "筒")), "cylinder", required=required)


def _ticket_number(data: dict, *, required: bool = True) -> int | None:
    value = _first(data, ("ticket", "ticket_no", "ticket_number", "no", "lot_no", "lot",
                          "签号", "签次"))
    if value is None:
        if required:
            raise ValueError("ticket is required")
        return None
    # Syntax is a positive integer; membership in the cylinder decides 404 so
    # that an out-of-range ticket number reads as "this cylinder has no such签".
    return _integer(value, "ticket", 1, 10**9)


def ensure_version(db, score_set: str, version: str, readings: dict[str, dict] | None = None,
                   note: str = "") -> int:
    row = db.execute("SELECT generation FROM lottery_score_version WHERE score_set=? AND version=?",
                     (score_set, version)).fetchone()
    if row is not None:
        generation = row["generation"]
    else:
        generation = head_generation(db, score_set) + 1
        db.execute("INSERT INTO lottery_score_version(score_set,version,generation,note) "
                   "VALUES(?,?,?,?)", (score_set, version, generation, note))
    for receipt_id, normalized in (readings or {}).items():
        reading = normalized["reading"]
        db.execute('''INSERT INTO lottery_receipt_reading
            (score_set,version,generation,receipt_id,verdict,position,meaning,translation,braille,
             fingerprint,evidence_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(score_set,version,receipt_id) DO UPDATE SET
              verdict=excluded.verdict,position=excluded.position,meaning=excluded.meaning,
              translation=excluded.translation,braille=excluded.braille,
              fingerprint=excluded.fingerprint,evidence_json=excluded.evidence_json''',
                   (score_set, version, generation, receipt_id, reading["verdict"],
                    reading["position"], reading["meaning"], reading["translation"],
                    reading["braille"], normalized["fingerprint"], encode(normalized["evidence"])))
    return generation


# ---------------------------------------------------------------------------
# Response shaping
# ---------------------------------------------------------------------------

def cylinder_payload(row, *, created: bool | None = None, progress: dict | None = None) -> dict:
    receipts = json.loads(row["receipts_json"])
    tickets = json.loads(row["tickets_json"])
    books = json.loads(row["books_json"])
    metrics = json.loads(row["metrics_json"])
    frontier = json.loads(row["frontier_json"])
    payload = {
        "cylinder": row["cylinder_id"], "cylinder_id": row["cylinder_id"],
        "cylinder_no": row["cylinder_id"], "cylinder_number": row["cylinder_id"],
        "id": row["cylinder_id"],
        "score_set": row["score_set"], "score_set_id": row["score_set"],
        "collection": row["score_set"],
        "issued_version": row["issued_version"], "version": row["issued_version"],
        "edition": row["issued_version"],
        "issued_generation": row["issued_generation"], "generation": row["issued_generation"],
        "receipt_count": len(receipts),
        "ticket_count": row["ticket_count"], "ticket_total": row["ticket_count"],
        "slots_per_ticket": row["slots_per_ticket"], "slots": row["slots_per_ticket"],
        "receipts": [{"receipt": item["receipt"], "receipt_id": item["receipt"],
                      "id": item["receipt"], "cabinet": item["cabinet"],
                      "cabinet_id": item["cabinet"]} for item in receipts],
        "tickets": tickets,
        "books": books,
        "miss_limit": row["miss_limit"], "cross_limit": row["cross_limit"],
        "preference": row["preference"], "selection": row["preference"],
        "book_misses": metrics["book_misses"],
        "book_miss_counts": metrics["book_miss_counts"],
        "cross_tickets": metrics["cross_tickets"],
        "cross_count": metrics["cross_count"],
        "worst_miss": metrics["worst_miss"],
        "hardest_books": metrics["hardest_books"],
        "occurrences_per_receipt": metrics["occurrences_per_receipt"],
        "pareto_frontier": frontier,
        "created_at": row["created_at"],
    }
    if created is not None:
        payload["created"] = created
    if progress is not None:
        payload["progress"] = progress
    return payload


def cylinder_progress(db, cylinder_id: str) -> dict:
    draws = db.execute("SELECT COUNT(*) AS c FROM lottery_draw WHERE cylinder_id=?",
                       (cylinder_id,)).fetchone()["c"]
    returns = db.execute("SELECT COUNT(*) AS c FROM lottery_return WHERE cylinder_id=?",
                         (cylinder_id,)).fetchone()["c"]
    settled = 0
    for draw in db.execute("SELECT draw_id,ticket_no FROM lottery_draw WHERE cylinder_id=?",
                           (cylinder_id,)).fetchall():
        if _round_state(db, cylinder_id, draw["draw_id"], draw["ticket_no"])["complete"]:
            settled += 1
    return {"draws": draws, "returns": returns, "settled_rounds": settled}


def _return_view(row) -> dict:
    reading = {"verdict": row["verdict"], "position": row["position"], "meaning": row["meaning"],
               "translation": row["translation"], "braille": row["braille"]}
    return {"return_id": row["return_id"], "slip_id": row["return_id"],
            "cylinder": row["cylinder_id"], "cylinder_id": row["cylinder_id"],
            "draw_id": row["draw_id"], "ticket_no": row["ticket_no"],
            "ticket": row["ticket_no"], "receipt": row["receipt_id"],
            "receipt_id": row["receipt_id"], "examiner": row["examiner"],
            "checked_version": row["checked_version"], "version": row["checked_version"],
            "verdict": row["verdict"], "result": row["verdict"],
            "reading": reading, "reading_fingerprint": row["fingerprint"],
            "created_at": row["created_at"]}


def _round_state(db, cylinder_id: str, scope_key: str, ticket_no: int) -> dict:
    row = get_cylinder_row(db, cylinder_id)
    tickets = json.loads(row["tickets_json"])
    ticket = tickets[ticket_no - 1]
    expected = list(ticket["receipts"])
    rows = db.execute('''SELECT * FROM lottery_return
        WHERE cylinder_id=? AND scope_key=? AND ticket_no=? ORDER BY rowid''',
                      (cylinder_id, scope_key, ticket_no)).fetchall()
    by_receipt = {item["receipt_id"]: item for item in rows}
    received = [rid for rid in expected if rid in by_receipt]
    complete = len(received) == len(expected)
    wrong_receipts = [rid for rid in received if by_receipt[rid]["verdict"] == VERDICT_ERROR]
    return {"cylinder": cylinder_id, "cylinder_id": cylinder_id,
            "scope_key": scope_key or None, "ticket_no": ticket_no,
            "ticket": ticket, "expected_receipts": expected,
            "checked_receipts": received,
            "returns": [_return_view(item) for item in rows if item["receipt_id"] in expected],
            "received": len(received), "expected": len(expected),
            "complete": complete, "status": "settled" if complete else "incomplete",
            "wrong_count": len(wrong_receipts) if complete else None,
            "wrong_receipts": wrong_receipts if complete else []}


# ---------------------------------------------------------------------------
# Actions: configuration and readback
# ---------------------------------------------------------------------------

def configure_cylinder(db, data):
    cfg = normalize_config(data)
    cylinder_id = cfg["cylinder"] or "cyl-" + cfg["digest"][:12]
    existing = db.execute("SELECT * FROM lottery_cylinder WHERE cylinder_id=?",
                          (cylinder_id,)).fetchone()
    if existing is not None:
        if existing["config_digest"] != cfg["digest"]:
            raise ServiceError(409, "cylinder_conflict",
                               f"Cylinder {cylinder_id} already holds a different configuration")
        return cylinder_payload(existing, created=False)

    try:
        plan = plan_payload(cfg["receipts"], cfg["ticket_count"], cfg["slots_per_ticket"],
                            cfg["books"], cfg["miss_limit"], cfg["cross_limit"], cfg["preference"])
    except AllocationInfeasible as exc:
        raise ServiceError(409, "lottery_allocation_infeasible", str(exc),
                           details=exc.details) from exc
    db.execute('''INSERT INTO lottery_cylinder(
        cylinder_id,score_set,issued_version,issued_generation,config_digest,receipts_json,
        ticket_count,slots_per_ticket,miss_limit,cross_limit,preference,books_json,
        tickets_json,metrics_json,frontier_json)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
               (cylinder_id, cfg["score_set"], cfg["version"], 0, cfg["digest"],
                encode(cfg["receipts"]), cfg["ticket_count"], cfg["slots_per_ticket"],
                cfg["miss_limit"], cfg["cross_limit"], cfg["preference"],
                encode(cfg["books"]), encode(plan["tickets"]),
                encode(plan["metrics"]), encode(plan["frontier"])))
    # The issued edition gets its generation from the version registry.
    issued_generation = ensure_version(db, cfg["score_set"], cfg["version"],
                                        cfg["initial_readings"])
    db.execute("UPDATE lottery_cylinder SET issued_generation=? WHERE cylinder_id=?",
               (issued_generation, cylinder_id))
    for item in cfg["receipts"]:
        db.execute('''INSERT INTO lottery_queue_receipt(score_set,receipt_id,cabinet,cylinder_id)
            VALUES(?,?,?,?) ON CONFLICT(score_set,receipt_id) DO UPDATE SET
              cabinet=excluded.cabinet,cylinder_id=excluded.cylinder_id''',
                   (cfg["score_set"], item["receipt"], item["cabinet"], cylinder_id))
    row = get_cylinder_row(db, cylinder_id)
    return cylinder_payload(row, created=True)


# Backward/forward-friendly function aliases for direct importers.
configure = configure_cylinder
create_cylinder = configure_cylinder
allocate_tickets = configure_cylinder


def read_cylinder(db, data):
    cylinder_id = _cylinder_id(data)
    row = get_cylinder_row(db, cylinder_id)
    return cylinder_payload(row, progress=cylinder_progress(db, cylinder_id))


get_cylinder = read_cylinder
read_tickets = read_cylinder


def read_ticket(db, data):
    cylinder_id = _cylinder_id(data)
    ticket_no = _ticket_number(data)
    row = get_cylinder_row(db, cylinder_id)
    if not 1 <= ticket_no <= row["ticket_count"]:
        raise ServiceError(404, "ticket_missing", f"Ticket {ticket_no} is not in cylinder {cylinder_id}")
    ticket = json.loads(row["tickets_json"])[ticket_no - 1]
    state = _round_state(db, cylinder_id, "", ticket_no)
    payload = {**ticket, "cylinder": cylinder_id, "cylinder_id": cylinder_id,
               "ticket_detail": ticket, "settlement": {
                   "complete": state["complete"], "received": state["received"],
                   "expected": state["expected"], "wrong_count": state["wrong_count"]}}
    return payload


get_ticket = read_ticket
inspect_ticket = read_ticket
check_ticket = read_ticket


def error_book_misses(db, data):
    cylinder_id = _cylinder_id(data)
    book_name = _label(_first(data, ("book", "book_name", "name", "册名", "错册名")), "book")
    row = get_cylinder_row(db, cylinder_id)
    metrics = json.loads(row["metrics_json"])
    books = json.loads(row["books_json"])
    if book_name not in metrics["book_misses"]:
        raise ServiceError(404, "error_book_missing",
                           f"Error book {book_name!r} was not a reference for cylinder {cylinder_id}")
    tickets = json.loads(row["tickets_json"])
    numbers = metrics["book_misses"][book_name]
    return {"cylinder": cylinder_id, "cylinder_id": cylinder_id, "book": book_name,
            "marked_receipts": next(book["receipts"] for book in books if book["name"] == book_name),
            "miss_limit": row["miss_limit"], "miss_count": len(numbers),
            "within_limit": len(numbers) <= row["miss_limit"],
            "missed_ticket_numbers": numbers,
            "missed_tickets": [{**tickets[number - 1], "missed_for_book": book_name} for number in numbers]}


book_misses = error_book_misses


# ---------------------------------------------------------------------------
# Actions: drawing and return slips
# ---------------------------------------------------------------------------

def uniform_ticket_number(ticket_count: int) -> int:
    """Uniform draw over ticket numbers 1..ticket_count (each ticket equal chance)."""
    return secrets.randbelow(ticket_count) + 1


def draw_ticket(db, data):
    cylinder_id = _cylinder_id(data)
    row = get_cylinder_row(db, cylinder_id)
    operator = _label(_first(data, ("operator", "examiner", "clerk", "reviewer", "person", "馆员")),
                      "operator", required=False, max_len=64)
    client_draw = _label(_first(data, ("draw_id", "round_id", "round", "check_id", "抽号")),
                          "draw_id", required=False)
    sequence = db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM lottery_draw WHERE cylinder_id=?",
                          (cylinder_id,)).fetchone()[0]
    draw_id = client_draw or f"{cylinder_id}-draw-{sequence:04d}"
    if db.execute("SELECT 1 FROM lottery_draw WHERE draw_id=?", (draw_id,)).fetchone():
        raise ServiceError(409, "draw_conflict", f"Draw id {draw_id} already exists")
    ticket_no = uniform_ticket_number(row["ticket_count"])
    db.execute("INSERT INTO lottery_draw(draw_id,cylinder_id,ticket_no,sequence,operator) "
               "VALUES(?,?,?,?,?)", (draw_id, cylinder_id, ticket_no, sequence, operator))
    draw_row = db.execute("SELECT * FROM lottery_draw WHERE draw_id=?", (draw_id,)).fetchone()
    ticket = json.loads(row["tickets_json"])[ticket_no - 1]
    return {"draw_id": draw_id, "round_id": draw_id, "cylinder": cylinder_id,
            "cylinder_id": cylinder_id, "sequence": sequence, "operator": operator,
            "ticket_no": ticket_no, "ticket_number": ticket_no,
            "ticket": ticket, "ticket_detail": ticket,
            "receipts": list(ticket["receipts"]), "receipt_ids": list(ticket["receipts"]),
            "cabinets": list(ticket["cabinets"]),
            "cross_cabinet": ticket["cross_cabinet"],
            "probability": 1 / row["ticket_count"],
            "equal_chance": True, "drawn_at": draw_row["created_at"]}


draw = draw_ticket
lottery_draw = draw_ticket


def _credit_for_return(db, cylinder_row, ret_row) -> dict:
    score_set = cylinder_row["score_set"]
    issued_generation = cylinder_row["issued_generation"]
    current_generation = head_generation(db, score_set)
    anchor = ret_row["fingerprint"]
    diverged, missing = [], []
    for generation in range(issued_generation + 1, current_generation + 1):
        reading = db.execute(
            "SELECT fingerprint FROM lottery_receipt_reading WHERE score_set=? "
            "AND receipt_id=? AND generation=?",
            (score_set, ret_row["receipt_id"], generation)).fetchone()
        if reading is None:
            missing.append(generation)
        elif reading["fingerprint"] != anchor:
            diverged.append(generation)
    if diverged:
        status, reason = "diverged", "reading_changed_between_versions"
    elif missing:
        status, reason = "incomplete", "reading_history_missing"
    else:
        status, reason = "credited", ""
    detail = {"diverged_generations": diverged, "missing_generations": missing,
              "issued_generation": issued_generation, "current_generation": current_generation}
    db.execute('''INSERT INTO lottery_credit(return_id,score_set,receipt_id,cylinder_id,draw_id,
        ticket_no,issued_generation,current_generation,fingerprint,status,reason,detail_json)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(return_id) DO UPDATE SET current_generation=excluded.current_generation,
          fingerprint=excluded.fingerprint,status=excluded.status,reason=excluded.reason,
          detail_json=excluded.detail_json,evaluated_at=CURRENT_TIMESTAMP''',
               (ret_row["return_id"], score_set, ret_row["receipt_id"], cylinder_row["cylinder_id"],
                ret_row["draw_id"], ret_row["ticket_no"], issued_generation, current_generation,
                anchor, status, reason, encode(detail)))
    return {"status": status, "reason": reason, "qualifies_as_current_review": status == "credited",
            **detail}


def submit_return(db, data):
    cylinder_id = _cylinder_id(data)
    cylinder_row = get_cylinder_row(db, cylinder_id)
    ticket_no = _ticket_number(data)
    if not 1 <= ticket_no <= cylinder_row["ticket_count"]:
        raise ServiceError(404, "ticket_missing", f"Ticket {ticket_no} is not in cylinder {cylinder_id}")
    tickets = json.loads(cylinder_row["tickets_json"])
    ticket = tickets[ticket_no - 1]
    receipt_id = _label(_first(data, ("receipt", "receipt_id", "receipt_no", "receipt_code",
                                      "code", "number", "id", "凭条", "编号")), "receipt")
    if receipt_id not in ticket["receipts"]:
        raise ServiceError(422, "receipt_not_on_ticket",
                           f"Receipt {receipt_id} is not a position on ticket {ticket_no}")
    return_id = _label(_first(data, ("return_id", "return_slip_id", "slip_id", "receipt_slip_id",
                                     "return_no", "slip", "回条", "回条编号")), "return_id")
    verdict = _verdict(_first(data, ("verdict", "result", "answer", "conclusion", "has_error",
                                     "有错无错", "结论")))
    if verdict is None:
        raise ValueError("verdict is required as error (有错) or correct (无错)")
    normalized_reading = normalize_reading(data.get("reading"), data)
    reading = normalized_reading["reading"]
    checked_version = _label(_first(data, ("version", "checked_version", "score_version",
                                           "edition", "核查谱版", "谱版")),
                             "version", required=False, max_len=64) or cylinder_row["issued_version"]
    examiner = _label(_first(data, ("examiner", "operator", "clerk", "reviewer", "person", "核查员")),
                      "examiner", required=False, max_len=64)
    draw_id = _label(_first(data, ("draw_id", "round_id", "round", "check_id")),
                     "draw_id", required=False)
    scope_key = draw_id or ""
    if draw_id is not None:
        draw_row = db.execute("SELECT * FROM lottery_draw WHERE draw_id=?", (draw_id,)).fetchone()
        if draw_row is None or draw_row["cylinder_id"] != cylinder_id:
            raise ServiceError(404, "draw_missing", f"Draw {draw_id} was not found in cylinder {cylinder_id}")
        if draw_row["ticket_no"] != ticket_no:
            raise ServiceError(409, "draw_ticket_mismatch",
                              f"Draw {draw_id} selected ticket {draw_row['ticket_no']}, not {ticket_no}")

    # The slip identity is its return id; the conflict rule compares the answer
    # (conclusion and reading against the bound ticket position and edition).
    # The submitter is metadata and does not change which answer the slip carries.
    answer_digest = payload_hash({"return_id": return_id, "cylinder": cylinder_id,
                                  "draw_id": scope_key, "ticket_no": ticket_no,
                                  "receipt": receipt_id, "verdict": verdict,
                                  "reading": [reading["verdict"], reading["position"],
                                              reading["meaning"], reading["translation"],
                                              reading["braille"]],
                                  "checked_version": checked_version})
    old = db.execute("SELECT * FROM lottery_return WHERE return_id=?", (return_id,)).fetchone()
    if old is not None:
        if old["digest"] != answer_digest:
            raise ServiceError(409, "duplicate_return_answer",
                               f"Return slip {return_id} was already recorded with a different "
                               "answer; the second slip is returned",
                               details={"return_id": return_id, "accepted": False,
                                        "existing_verdict": old["verdict"],
                                        "submitted_verdict": verdict,
                                        "existing_receipt": old["receipt_id"],
                                        "submitted_receipt": receipt_id})
        credit = _credit_for_return(db, cylinder_row, old)
        state = _round_state(db, cylinder_id, old["scope_key"], old["ticket_no"])
        return {"return_id": return_id, "accepted": True, "duplicated": True,
                "cylinder": cylinder_id, "cylinder_id": cylinder_id,
                "draw_id": old["draw_id"], "ticket_no": old["ticket_no"],
                "ticket_number": old["ticket_no"], "receipt": old["receipt_id"],
                "receipt_id": old["receipt_id"], "verdict": old["verdict"],
                "result": old["verdict"], "reading": json.loads(old["reading_json"]),
                "reading_fingerprint": old["fingerprint"],
                "checked_version": old["checked_version"], "examiner": old["examiner"],
                "round_complete": state["complete"], "complete": state["complete"],
                "received": state["received"], "expected": state["expected"],
                "wrong_count": state["wrong_count"], "reported_wrong_count": state["wrong_count"],
                "wrong_receipts": state["wrong_receipts"], "credit": credit,
                "round": state}

    covered = db.execute('''SELECT return_id FROM lottery_return
        WHERE cylinder_id=? AND scope_key=? AND ticket_no=? AND receipt_id=?''',
                         (cylinder_id, scope_key, ticket_no, receipt_id)).fetchone()
    if covered is not None:
        raise ServiceError(409, "position_already_returned",
                           f"Position {receipt_id} on ticket {ticket_no} already has return "
                           f"{covered['return_id']}; only one answer is accepted",
                           details={"return_id": covered["return_id"], "accepted": False})
    try:
        db.execute('''INSERT INTO lottery_return(return_id,cylinder_id,draw_id,scope_key,ticket_no,
            receipt_id,examiner,checked_version,verdict,position,meaning,translation,braille,
            fingerprint,reading_json,digest)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (return_id, cylinder_id, draw_id, scope_key, ticket_no, receipt_id, examiner,
                    checked_version, verdict, reading["position"], reading["meaning"],
                    reading["translation"], reading["braille"], normalized_reading["fingerprint"],
                    encode({"reading": reading, "evidence": normalized_reading["evidence"]}),
                    answer_digest))
    except sqlite3.IntegrityError as exc:
        raise ServiceError(409, "duplicate_return",
                           "The same return position or return id was submitted concurrently; "
                           "only the first answer is kept") from exc
    new_row = db.execute("SELECT * FROM lottery_return WHERE return_id=?", (return_id,)).fetchone()
    credit = _credit_for_return(db, cylinder_row, new_row)
    state = _round_state(db, cylinder_id, scope_key, ticket_no)
    return {"return_id": return_id, "accepted": True, "duplicated": False,
            "cylinder": cylinder_id, "cylinder_id": cylinder_id,
            "draw_id": draw_id, "ticket_no": ticket_no, "ticket_number": ticket_no,
            "receipt": receipt_id, "receipt_id": receipt_id, "verdict": verdict,
            "result": verdict, "reading": {"reading": reading,
                                           "evidence": normalized_reading["evidence"]},
            "reading_fingerprint": normalized_reading["fingerprint"],
            "checked_version": checked_version, "examiner": examiner,
            "round_complete": state["complete"], "complete": state["complete"],
            "received": state["received"], "expected": state["expected"],
            "wrong_count": state["wrong_count"], "reported_wrong_count": state["wrong_count"],
            "wrong_receipts": state["wrong_receipts"], "credit": credit, "round": state}


submit_return_slip = submit_return
record_return = submit_return


def read_draw(db, data):
    draw_id = _label(_first(data, ("draw_id", "round_id", "draw", "check_id")), "draw_id")
    row = db.execute("SELECT * FROM lottery_draw WHERE draw_id=?", (draw_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "draw_missing", f"Draw {draw_id} was not found")
    state = _round_state(db, row["cylinder_id"], draw_id, row["ticket_no"])
    return {"draw_id": draw_id, "round_id": draw_id, "cylinder": row["cylinder_id"],
            "cylinder_id": row["cylinder_id"], "sequence": row["sequence"],
            "operator": row["operator"], "drawn_at": row["created_at"], **state}


read_round = read_draw
round_report = read_draw


def cylinder_report(db, data):
    cylinder_id = _cylinder_id(data)
    row = get_cylinder_row(db, cylinder_id)
    progress = cylinder_progress(db, cylinder_id)
    draw_reports = []
    wrong_total = 0
    settled = 0
    for draw in db.execute("SELECT * FROM lottery_draw WHERE cylinder_id=? ORDER BY sequence",
                           (cylinder_id,)).fetchall():
        state = _round_state(db, cylinder_id, draw["draw_id"], draw["ticket_no"])
        if state["complete"]:
            settled += 1
            wrong_total += state["wrong_count"] or 0
        draw_reports.append({"draw_id": draw["draw_id"], "sequence": draw["sequence"],
                             "ticket_no": draw["ticket_no"], "operator": draw["operator"],
                             "complete": state["complete"], "wrong_count": state["wrong_count"],
                             "checked_receipts": state["checked_receipts"]})
    direct = []
    for ticket in json.loads(row["tickets_json"]):
        state = _round_state(db, cylinder_id, "", ticket["ticket_no"])
        if state["returns"]:
            direct.append({"ticket_no": ticket["ticket_no"], "complete": state["complete"],
                           "wrong_count": state["wrong_count"],
                           "checked_receipts": state["checked_receipts"]})
    metrics = json.loads(row["metrics_json"])
    return {"cylinder": cylinder_id, "cylinder_id": cylinder_id,
            "score_set": row["score_set"], "progress": progress,
            "settled_rounds": settled, "wrong_findings_total": wrong_total,
            "draw_reports": draw_reports, "direct_ticket_checks": direct,
            "book_misses": metrics["book_misses"], "cross_count": metrics["cross_count"],
            "worst_miss": metrics["worst_miss"]}


report = cylinder_report


# ---------------------------------------------------------------------------
# Actions: score versions, pending queue and manual reviews
# ---------------------------------------------------------------------------

def publish_score_version(db, data):
    score_set = _label(_first(data, ("score_set", "score_set_id", "collection", "谱集")), "score_set")
    version = _label(_first(data, ("version", "edition", "score_version", "谱版")), "version", max_len=64)
    readings_raw = data.get("readings")
    if readings_raw is None:
        readings_raw = _first(data, ("reading_map", "version_readings", "读法"))
    readings = _normalize_readings_input(readings_raw)
    note = ""
    if data.get("note") is not None:
        note = _label(data.get("note"), "note", required=False, max_len=MAX_TEXT) or ""
    existed = db.execute("SELECT 1 FROM lottery_score_version WHERE score_set=? AND version=?",
                         (score_set, version)).fetchone() is not None
    generation = ensure_version(db, score_set, version, readings, note)
    # Re-evaluate every return of this score set against the new head edition.
    credits = {"credited": 0, "diverged": 0, "incomplete": 0}
    returns = db.execute('''SELECT r.* FROM lottery_return r
        JOIN lottery_cylinder c ON c.cylinder_id=r.cylinder_id WHERE c.score_set=?''',
                         (score_set,)).fetchall()
    for ret in returns:
        cyl = db.execute("SELECT * FROM lottery_cylinder WHERE cylinder_id=?",
                         (ret["cylinder_id"],)).fetchone()
        result = _credit_for_return(db, cyl, ret)
        credits[result["status"]] = credits.get(result["status"], 0) + 1
    head_version = db.execute("SELECT version FROM lottery_score_version WHERE score_set=? "
                              "ORDER BY generation DESC LIMIT 1", (score_set,)).fetchone()["version"]
    return {"score_set": score_set, "version": version, "generation": generation,
            "current_version": head_version, "current_generation": head_generation(db, score_set),
            "created": not existed, "readings": len(readings), "credits": credits}


publish_version = publish_score_version
register_version = publish_score_version
advance_version = publish_score_version


def _receipt_credit_status(db, score_set: str, receipt_id: str, head_generation_value: int) -> dict | None:
    returns = db.execute('''SELECT r.* FROM lottery_return r
        JOIN lottery_cylinder c ON c.cylinder_id=r.cylinder_id
        WHERE c.score_set=? AND r.receipt_id=? ORDER BY r.rowid''',
                         (score_set, receipt_id)).fetchall()
    best = None
    diverged = []
    for ret in returns:
        cyl = db.execute("SELECT * FROM lottery_cylinder WHERE cylinder_id=?",
                         (ret["cylinder_id"],)).fetchone()
        evaluation = _credit_for_return(db, cyl, ret)
        ref = {"return_id": ret["return_id"], "cylinder": ret["cylinder_id"],
               "draw_id": ret["draw_id"], "ticket_no": ret["ticket_no"],
               "verdict": ret["verdict"], "status": evaluation["status"],
               "reason": evaluation["reason"], **{k: v for k, v in evaluation.items()
                                                  if k in ("diverged_generations", "missing_generations")}}
        if evaluation["status"] == "credited":
            return ref
        if evaluation["status"] == "diverged":
            diverged.extend(evaluation["diverged_generations"])
        if best is None:
            best = ref
    if diverged:
        return {"status": "diverged", "reason": "reading_changed_between_versions",
                "diverged_generations": sorted(set(diverged))}
    return best


def pending_queue(db, data):
    score_set = _label(_first(data, ("score_set", "score_set_id", "collection", "谱集")), "score_set")
    current_generation = head_generation(db, score_set)
    current_version_row = db.execute(
        "SELECT version FROM lottery_score_version WHERE score_set=? AND generation=?",
        (score_set, current_generation)).fetchone() if current_generation else None
    current_version = current_version_row["version"] if current_version_row else None
    rows = db.execute("SELECT * FROM lottery_queue_receipt WHERE score_set=? ORDER BY receipt_id",
                      (score_set,)).fetchall()
    items = []
    counts = {"pending": 0, "credited_lottery": 0, "reviewed_manual": 0}
    for q in rows:
        manual = db.execute('''SELECT * FROM lottery_manual_review
            WHERE score_set=? AND receipt_id=? AND generation=?''',
                            (score_set, q["receipt_id"], current_generation)).fetchone()
        if manual is not None:
            status = "reviewed_manual"
            reason = "current_manual_review"
            manual_view = {"examiner": manual["examiner"], "verdict": manual["verdict"],
                           "version": manual["version"], "generation": manual["generation"],
                           "note": manual["note"], "reviewed_at": manual["created_at"]}
            credit = None
        else:
            manual_view = None
            credit = _receipt_credit_status(db, score_set, q["receipt_id"], current_generation)
            if credit is not None and credit["status"] == "credited":
                status, reason = "credited_lottery", "lottery_return_matches_all_versions"
            elif credit is not None and credit["status"] == "diverged":
                status, reason = "pending", "reading_changed_between_versions"
            elif credit is not None:
                status, reason = "pending", credit.get("reason") or "reading_history_missing"
            else:
                status, reason = "pending", "awaiting_lottery_check"
        return_count = db.execute('''SELECT COUNT(*) AS c FROM lottery_return r
            JOIN lottery_cylinder c ON c.cylinder_id=r.cylinder_id
            WHERE c.score_set=? AND r.receipt_id=?''', (score_set, q["receipt_id"])).fetchone()["c"]
        counts[status if status in counts else "pending"] += 1
        items.append({"receipt": q["receipt_id"], "receipt_id": q["receipt_id"],
                      "cabinet": q["cabinet"], "cabinet_id": q["cabinet"],
                      "status": status, "reason": reason,
                      "manual_review": manual_view, "lottery_credit": credit,
                      "return_count": return_count,
                      "current_version": current_version, "current_generation": current_generation})
    return {"score_set": score_set, "current_version": current_version,
            "current_generation": current_generation, "total": len(items),
            "counts": counts, "queue": items, "items": items}


queue = pending_queue
list_pending = pending_queue


def record_manual_review(db, data):
    score_set = _label(_first(data, ("score_set", "score_set_id", "collection", "谱集")), "score_set")
    receipt_id = _label(_first(data, ("receipt", "receipt_id", "receipt_no", "id", "凭条", "编号")),
                        "receipt")
    examiner = _label(_first(data, ("examiner", "reviewer", "operator", "clerk", "核查员", "馆员")),
                      "examiner", max_len=64)
    version = _label(_first(data, ("version", "edition", "score_version", "谱版")),
                     "version", required=False, max_len=64)
    note = _label(data.get("note") or data.get("comment"), "note", required=False, max_len=MAX_TEXT) or ""
    verdict = _verdict(_first(data, ("verdict", "result", "answer", "结论")), default=None)
    normalized_reading = normalize_reading(data.get("reading"), data) if (
        data.get("reading") or any(key in data for key in
                                    ("position", "meaning", "translation", "braille"))) else None
    if version is None:
        version = db.execute("SELECT version FROM lottery_score_version WHERE score_set=? "
                             "ORDER BY generation DESC LIMIT 1", (score_set,)).fetchone()
        version = version["version"] if version else "v1"
    generation = ensure_version(db, score_set, version)
    head = head_generation(db, score_set)
    if generation != head:
        raise ServiceError(409, "manual_review_stale",
                           f"Manual review must target the current version (generation {head}), "
                           f"not generation {generation}")
    # A manual review can also register a receipt that was not circled yet.
    db.execute('''INSERT INTO lottery_queue_receipt(score_set,receipt_id,cabinet,cylinder_id)
        VALUES(?,?,?,?) ON CONFLICT(score_set,receipt_id) DO NOTHING''',
               (score_set, receipt_id,
                _label(data.get("cabinet") or _first(data, ("cabinet", "柜子")),
                       "cabinet", required=False, max_len=64) or "default", "manual"))
    reading_json = encode(normalized_reading) if normalized_reading else "{}"
    existing = db.execute("SELECT * FROM lottery_manual_review WHERE score_set=? AND receipt_id=? "
                          "AND version=?", (score_set, receipt_id, version)).fetchone()
    if existing is not None:
        same = (existing["examiner"] == examiner and existing["verdict"] == verdict
                and existing["note"] == note and existing["reading_json"] == reading_json)
        if not same:
            raise ServiceError(409, "manual_review_conflict",
                               "This receipt already has a different manual review for the version")
        return {"score_set": score_set, "receipt": receipt_id, "version": version,
                "generation": generation, "examiner": examiner, "created": False,
                "status": "reviewed_manual"}
    db.execute('''INSERT INTO lottery_manual_review(score_set,receipt_id,version,generation,
        examiner,verdict,reading_json,note) VALUES(?,?,?,?,?,?,?,?)''',
               (score_set, receipt_id, version, generation, examiner, verdict, reading_json, note))
    return {"score_set": score_set, "receipt": receipt_id, "version": version,
            "generation": generation, "examiner": examiner, "created": True,
            "status": "reviewed_manual"}


manual_review = record_manual_review


# ---------------------------------------------------------------------------
# Action registry (canonical names plus compatibility aliases)
# ---------------------------------------------------------------------------

ACTIONS = {
    # 配签 / cylinder configuration and readback
    "configure-lottery-cylinder": configure_cylinder,
    "create-lottery-cylinder": configure_cylinder,
    "setup-lottery-cylinder": configure_cylinder,
    "allocate-lottery-tickets": configure_cylinder,
    "configure-lottery": configure_cylinder,
    "create-lottery": configure_cylinder,
    "lottery-configure": configure_cylinder,
    "lottery-allocate": configure_cylinder,
    "lottery-score-lottery": configure_cylinder,
    "score-lottery-configure": configure_cylinder,
    "prepare-lottery-cylinder": configure_cylinder,
    "read-lottery-cylinder": read_cylinder,
    "get-lottery-cylinder": read_cylinder,
    "inspect-lottery-cylinder": read_cylinder,
    "list-lottery-tickets": read_cylinder,
    "read-lottery-tickets": read_cylinder,
    "lottery-cylinder": read_cylinder,
    "lottery-read-cylinder": read_cylinder,
    # 查签 / ticket read
    "read-lottery-ticket": read_ticket,
    "get-lottery-ticket": read_ticket,
    "inspect-lottery-ticket": read_ticket,
    "query-lottery-ticket": read_ticket,
    "lookup-lottery-ticket": read_ticket,
    "check-lottery-ticket": read_ticket,
    "lottery-ticket": read_ticket,
    "lottery-read-ticket": read_ticket,
    # 抽签 / draw
    "draw-lottery-ticket": draw_ticket,
    "draw-lottery": draw_ticket,
    "draw-score-check": draw_ticket,
    "draw-score": draw_ticket,
    "lottery-draw": draw_ticket,
    "pick-lottery-ticket": draw_ticket,
    "lottery-draw-ticket": draw_ticket,
    "lottery-check-score": draw_ticket,
    # 回条 / return slips
    "submit-review-return": submit_return,
    "submit-lottery-return": submit_return,
    "submit-lottery-return-slip": submit_return,
    "record-review-return": submit_return,
    "record-verification-return": submit_return,
    "submit-check-result": submit_return,
    "submit-reading-return": submit_return,
    "submit-receipt-return": submit_return,
    "submit-reading-slip": submit_return,
    "record-reading-return": submit_return,
    "submit-verification-slip": submit_return,
    "verify-receipt": submit_return,
    "record-score-verification": submit_return,
    "lottery-submit-return": submit_return,
    "lottery-return": submit_return,
    # 报数 / round reports
    "read-lottery-draw": read_draw,
    "read-lottery-round": read_draw,
    "lottery-round-report": read_draw,
    "lottery-report": cylinder_report,
    "read-lottery-result": read_draw,
    "lottery-round": read_draw,
    "lottery-cylinder-report": cylinder_report,
    "read-lottery-report": cylinder_report,
    "lottery-summary": cylinder_report,
    # 旧错册复查
    "read-error-book": error_book_misses,
    "inspect-error-book": error_book_misses,
    "error-book-misses": error_book_misses,
    "read-lottery-error-book": error_book_misses,
    "lottery-book-misses": error_book_misses,
    # 谱版 / versions
    "publish-lottery-score-version": publish_score_version,
    "publish-score-version": publish_score_version,
    "publish-score-edition": publish_score_version,
    "register-score-version": publish_score_version,
    "register-score-edition": publish_score_version,
    "advance-score-version": publish_score_version,
    "record-score-version": publish_score_version,
    "new-score-version": publish_score_version,
    "lottery-publish-version": publish_score_version,
    # 待复核队列与人工复核
    "pending-review-queue": pending_queue,
    "list-pending-review": pending_queue,
    "list-pending-reviews": pending_queue,
    "pending-receipts": pending_queue,
    "pending-review": pending_queue,
    "review-queue": pending_queue,
    "reading-review-queue": pending_queue,
    "lottery-review-queue": pending_queue,
    "lottery-pending-queue": pending_queue,
    "lottery-queue": pending_queue,
    "record-manual-review": record_manual_review,
    "submit-manual-review": record_manual_review,
    "review-pending-receipt": record_manual_review,
    "record-current-review": record_manual_review,
    "lottery-manual-review": record_manual_review,
}
