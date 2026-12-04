"""Team-draft interleaving and guarded attribution of animation preview selections."""
from hashlib import sha256
from math import sqrt

from ..errors import ServiceError
from . import catalog, decisions, revisions, signals

ACTION = "interleave-previews"
OBSERVATIONS = {"preview-click"}
DISPOSITIONS = {"reviewed", "discarded"}


def candidate(facets):
    return catalog.require_features(facets, {"editorial": (0, 100), "render_quality": (0, 100),
                                              "duration": (1, 600), "loops": (0, 1)})


def validate(config):
    rules = catalog.require_features(config, {"depth": (2, 20), "click_window": (1, 86400),
                                              "max_duration": (1, 600), "quality_floor": (0, 100),
                                              "minimum_tokens": (1, 5), "balance": (0, 100)})
    return rules


def lexical(query, title):
    q = set(query)
    t = set(catalog.tokens(title))
    if not q or not t:
        return 0.0
    return len(q & t) / sqrt(len(q) * len(t))


def alternatives(entries, query, rules):
    baseline = []
    challenger = []
    for item in entries:
        props = item["facets"]
        if props["duration"] > rules["max_duration"] or props["render_quality"] < rules["quality_floor"]:
            continue
        hits = set(query) & set(catalog.tokens(item["title"]))
        if len(hits) < rules["minimum_tokens"]:
            continue
        relevance = lexical(query, item["title"])
        editorial = props["editorial"] / 100
        rendering = props["render_quality"] / 100
        balance = rules["balance"] / 100
        baseline.append((item["id"], relevance + editorial))
        challenger.append((item["id"], 2 * relevance + balance * rendering + 0.15 * props["loops"]))
    return [[key for key, _ in sorted(ranking, key=lambda pair: (-pair[1], pair[0]))]
            for ranking in (baseline, challenger)]


def draft(first, queues, maximum):
    teams = ("editorial", "render-aware")
    queues = [iter(queue) for queue in queues]
    issued = set()
    slate = []
    for offset in range(maximum):
        team = (offset + first) % 2
        for index in (team, 1 - team):
            chosen = next((key for key in queues[index] if key not in issued), None)
            if chosen is not None:
                issued.add(chosen)
                slate.append({"id": chosen, "team": teams[index], "position": len(slate) + 1})
                break
        else:
            break
    return slate


def compute(db, listing, experiment, when, data):
    rules = experiment.content
    visitor = revisions.identifier(data["visitor"])
    query = catalog.expand(data["query"], listing.content["aliases"])
    if not query:
        raise ValueError("An empty animation query cannot enter an interleaving experiment")
    eligible = catalog.qualified(listing, when, data.get("locale"))
    votes = alternatives(eligible, query, rules)
    cohort = sha256(f"{visitor}:{experiment.generation}".encode()).digest()[0] % 2
    slate = draft(cohort, votes, rules["depth"])
    return {"ranking": slate, "query": list(query), "candidate_count": len(votes[0]),
            "deadline": when + rules["click_window"], "visitor": visitor,
            "eligibility": "sample" if slate else "empty"}


def check_signal(db, data):
    click = signals.Observation.parse(data)
    if click.kind != "preview-click":
        raise ValueError("Only preview selection signals belong to this service")
    decision = decisions.read(db, click.subject)
    if not decision["created"] <= click.time <= decision["body"]["deadline"]:
        raise ServiceError(409, "attribution_expired", "Click is outside the issued preview window")
    slot = next((row for row in decision["body"]["ranking"] if row["position"] == click.value), None)
    if (not slot or click.details.get("id") != slot["id"]
            or click.details.get("visitor") != decision["body"]["visitor"]
            or click.details.get("team") != slot["team"]):
        raise ServiceError(422, "selection_mismatch", "Click does not match the issued preview and visitor")
    votes = signals.window(db, click.subject, click.kind, decision["created"], decision["body"]["deadline"])
    if any(row["event"] != click.key for row in votes):
        raise ServiceError(409, "selection_recorded", "Only the first preview selection is credited")


def credit(db, data):
    issue = decisions.read(db, data["decision"])
    window = issue["body"]["deadline"]
    eligible = signals.window(db, issue["decision"], "preview-click", issue["created"], window)
    return {"decision": issue["decision"], "assigned": len(issue["body"]["ranking"]),
            "credited_team": eligible[0]["details"]["team"] if eligible else None,
            "selection": eligible[0]["details"]["id"] if eligible else None,
            "receipt": eligible[0]["event"] if eligible else None,
            "policy_generation": issue["sources"][1]["generation"]}


def diagnostics(db, data):
    issued = decisions.read(db, data["decision"])
    slate = issued["body"]["ranking"]
    counts = {team: len([row for row in slate if row["team"] == team])
              for team in ("editorial", "render-aware")}
    return {"decision": issued["decision"], "first_team": slate[0]["team"] if slate else None,
            "allocations": counts, "rendered": len(slate), "depth": len(slate)}


EXTRA_ACTIONS = {"read-preview-credit": credit, "preview-team-exposure": diagnostics}


def experiment_summary(db, data):
    key = revisions.identifier(data["key"])
    after = revisions.number(data.get("since", 0))
    generation = revisions.number(data["generation"], 1)
    stats = {"editorial": {"impressions": 0, "selections": 0},
             "render-aware": {"impressions": 0, "selections": 0}}
    decisions_page = decisions.list_recent(db, {"key": key, "since": after, "limit": 100})
    comparable = 0
    for row in decisions_page["decisions"]:
        record = decisions.read(db, row["decision"])
        if record["sources"][1]["generation"] != generation:
            continue
        if {item["team"] for item in record["body"]["ranking"]} != set(stats):
            continue
        comparable += 1
        for item in record["body"]["ranking"]:
            stats[item["team"]]["impressions"] += 1
        team = credit(db, {"decision": record["decision"]})["credited_team"]
        if team:
            stats[team]["selections"] += 1
    return {"generation": generation, "comparable": comparable, "teams": stats}


EXTRA_ACTIONS["summarize-preview-experiment"] = experiment_summary
