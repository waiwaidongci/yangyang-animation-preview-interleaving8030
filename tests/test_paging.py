import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError

POLICY = {"depth": 4, "click_window": 60, "max_duration": 45, "quality_floor": 40,
          "minimum_tokens": 1, "balance": 90}
NAMES = [f"c{index}" for index in range(8)]


def candidate(name):
    return {"id": name, "title": f"walk {name}",
            "facets": {"editorial": 60, "render_quality": 60, "duration": 10, "loops": 0},
            "begin": 100, "end": 5000}


class PagedSearches(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "paging.sqlite3",
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.rows = [candidate(name) for name in NAMES]
        self.generation = 0
        self.release(self.rows)
        self.app.dispatch("stage-policy", {"key": "main", "policy": POLICY})
        self.app.dispatch("publish-policy", {"key": "main", "revision": 1,
                                             "generation": 0, "reason": "initial"})
        self.base = {"key": "main", "visitor": "editor", "query": "walk"}

    def release(self, rows):
        staged = self.app.dispatch("stage-catalog",
                                   {"key": "main", "candidates": rows})[0]
        released = self.app.dispatch("publish-catalog", {
            "key": "main", "revision": staged["revision"], "generation": self.generation,
            "reason": f"release {self.generation + 1}"})[0]
        self.generation += 1
        self.rows = rows
        return released

    def delist(self, victims):
        self.release([row for row in self.rows if row["id"] not in victims])

    def rst(self, decision="s1", time=120, size=2, **extra):
        return self.app.dispatch("interleave-previews",
                                 self.base | {"decision": decision, "time": time,
                                              "page_size": size} | extra)

    def call(self, **extra):
        return self.rst(**extra)

    def open_search(self, decision="s1", size=2):
        page, _ = self.rst(decision=decision, size=size)
        pages = [page]
        while page["has_more"]:
            page, _ = self.call(decision=decision, time=130 + page["page"], size=size,
                                page=page["page"] + 1)
            pages.append(page)
        return pages

    def issues(self):
        with self.app.storage.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT search,candidate,page,receipt FROM preview_issue ORDER BY sequence")]

    def page_versions(self, search="s1", page=None):
        query = "SELECT page,version,receipt FROM preview_page WHERE search=?"
        values = (search,) if page is None else (search, page)
        query += "" if page is None else " AND page=?"
        with self.app.storage.connection() as db:
            return [dict(row) for row in db.execute(query + " ORDER BY page,version", values)]

    def order_ids(self, search="s1"):
        with self.app.storage.connection() as db:
            row = db.execute("SELECT order_items FROM preview_search WHERE search=?",
                             (search,)).fetchone()
        return [item["id"] for item in json.loads(row["order_items"])]

    def test_pages_walk_the_first_order_and_stop_at_the_end(self):
        pages = self.open_search()
        served = [entry["id"] for page in pages for entry in page["ranking"]]
        self.assertEqual(len(served), len(set(served)))
        self.assertEqual(served, self.order_ids())
        self.assertEqual([page["page"] for page in pages], [1, 2, 3, 4])
        revised = [row | {"facets": row["facets"] | {"render_quality": 95}}
                   for row in self.rows]
        self.release(revised)
        later, _ = self.call(time=200, page=5)
        self.assertEqual(later["ranking"], [])
        self.assertFalse(later["has_more"])

    def test_retry_keeps_the_rest_and_refills_vacated_slots(self):
        page_one, _ = self.first_page()
        victim = page_one["ranking"][0]["id"]
        kept = [entry for entry in page_one["ranking"][1:]]
        self.delist({victim})
        retried, _ = self.call(time=150, page=1)
        returned = [entry["id"] for entry in retried["ranking"]]
        self.assertNotIn(victim, returned)
        self.assertEqual([entry for entry in returned if entry in
                          [slot["id"] for slot in kept]],
                         [slot["id"] for slot in kept])
        added = {item["candidate"] for item in self.issues()} - set(
            [slot["id"] for slot in page_one["ranking"]])
        self.assertEqual(len(added), len(returned) - len(kept))
        self.assertEqual(len(retried["ranking"]), len(page_one["ranking"]))
        again, _ = self.call(time=160, page=1)
        self.assertFalse(again["inserted"])
        self.assertEqual(again["receipt"], retried["receipt"])
        self.assertEqual(len(self.issues()), 2 + len(added))

    def first_page(self, **extra):
        return self.rst(**extra)

    def test_refill_uses_the_original_order(self):
        page_one, _ = self.first_page()
        order = self.order_ids()
        issued = {slot["id"] for slot in page_one["ranking"]}
        unused = [name for name in order if name not in issued]
        victim = page_one["ranking"][0]["id"]
        self.delist({victim})
        retried, _ = self.call(time=150, page=1)
        refills = [entry["id"] for entry in retried["ranking"]
                   if entry["id"] not in issued]
        self.assertTrue(refills)
        self.assertEqual(refills, unused[:len(refills)])
        self.assertEqual(len(retried["ranking"]), len(page_one["ranking"]))

    def test_original_receipt_reads_back_unchanged(self):
        page_one, _ = self.first_page()
        victim = page_one["ranking"][0]["id"]
        self.delist({victim})
        self.call(time=150, page=1)
        original = self.app.dispatch("read-preview-page",
                                     {"receipt": page_one["receipt"]})[0]
        self.assertEqual(original["ranking"], page_one["ranking"])
        self.assertEqual(original["deadline"], page_one["deadline"])

    def test_relisted_candidate_only_joins_new_searches(self):
        page_one, _ = self.first_page()
        victim = page_one["ranking"][0]["id"]
        self.delist({victim})
        self.release(self.rows + [candidate(victim)])
        retried, _ = self.call(time=200, page=1)
        self.assertNotIn(victim, [entry["id"] for entry in retried["ranking"]])
        fresh, _ = self.rst(decision="s2")
        self.assertIn(victim, [entry["id"] for entry in fresh["ranking"]])

    def test_delisting_removes_candidates_from_later_pages(self):
        page_one, _ = self.first_page()
        page_two, _ = self.call(time=131, page=2)
        victim = page_two["ranking"][0]["id"]
        self.delist({victim})
        later = [self.call(time=140, page=3)[0], self.call(time=141, page=4)[0]]
        served = [entry["id"] for page in later for entry in page["ranking"]]
        self.assertNotIn(victim, served)
        self.assertEqual(len(served), len(set(served)))
        already = ([entry["id"] for entry in page_one["ranking"]]
                   + [entry["id"] for entry in page_two["ranking"]])
        self.assertNotIn(victim, [entry["id"] for page in later
                                  for entry in page["ranking"]])
        self.assertEqual(set(served) | set(already), set(NAMES))

    def test_page_must_advance_one_at_a_time(self):
        self.first_page()
        with self.assertRaises(ServiceError) as error:
            self.call(time=130, page=3)
        self.assertEqual(error.exception.status, 409)
        with self.assertRaises(ServiceError):
            self.rst(decision="s2", page=2)

    def test_exhaustion_delivers_a_short_page(self):
        self.rows = [candidate("x"), candidate("y"), candidate("z")]
        self.release(self.rows)
        page_one, _ = self.first_page(size=2)
        page_two, _ = self.call(time=131, size=2, page=2)
        victim = page_two["ranking"][0]["id"]
        self.delist({victim})
        retried, _ = self.call(time=150, size=2, page=2)
        self.assertEqual(len(retried["ranking"]), len(page_two["ranking"]) - 1)
        self.assertEqual([entry["position"] for entry in retried["ranking"]],
                         list(range(1, len(retried["ranking"]) + 1)))

    def test_concurrent_retries_of_a_page_apply_one_refill(self):
        page_one, _ = self.first_page()
        victim = page_one["ranking"][0]["id"]
        self.delist({victim})
        payload = self.base | {"decision": "s1", "time": 150, "page_size": 2, "page": 1}
        before = len(self.issues())

        def worker(_):
            return self.app.dispatch("interleave-previews", payload)

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(worker, range(4)))
        receipts = {result["receipt"] for result, _ in outcomes}
        inserted = sorted(result["inserted"] for result, _ in outcomes)
        with self.app.storage.connection() as db:
            versions = db.execute(
                "SELECT count(*) FROM preview_page WHERE search='s1' AND page=1").fetchone()[0]
            issued = db.execute(
                "SELECT count(*) FROM preview_issue WHERE search='s1'").fetchone()[0]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(inserted, [False, False, False, True])
        self.assertEqual(versions, 2)
        self.assertEqual(issued, before + 1)


if __name__ == "__main__":
    unittest.main()
