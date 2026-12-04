import unittest

from service.domain import policy

from . import test_policy


def exercise(case, action):
    response, _ = case.app.dispatch(action, {"decision": case.call["decision"]})
    return response


class PreviewAttribution(unittest.TestCase):
    setUp = test_policy.ServicePolicy.setUp
    bootstrap = test_policy.ServicePolicy.bootstrap

    def test_draft_fills_from_other_team_if_first_is_exhausted(self):
        rows = policy.draft(0, [["walk"], ["walk", "jump", "turn"]], 5)
        self.assertEqual([row["id"] for row in rows], ["walk", "jump", "turn"])
        self.assertEqual([row["team"] for row in rows], ["editorial", "render-aware", "render-aware"])

    def test_first_click_validates_the_exposed_variant(self):
        self.bootstrap()
        issued, _ = self.app.dispatch(policy.ACTION, self.call)
        slate = issued["ranking"]
        click = {"event": "one", "subject": issued["decision"], "kind": "preview-click",
                 "time": 122, "value": 1, "details": slate[0] | {"visitor": "editor-a"}}
        self.app.dispatch("record-signal", click)
        self.assertEqual(exercise(self, "read-preview-credit")["credited_team"], slate[0]["team"])

    def test_term_similarity_is_zero_for_unrelated_previews(self):
        self.assertEqual(policy.lexical(("walk",), "tide loop"), 0)
        self.assertEqual(policy.lexical(("walk", "loop"), "Walk loop"), 1)
