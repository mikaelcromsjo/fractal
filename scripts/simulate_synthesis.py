#!/usr/bin/env python3
"""Simulate the synthesis step after a Fractal's final round (run on the host).

The final Circle turns its contributions, comments and scores into one
one-page proposal with an appendix:

  1. draft    - the top 3 representatives (gold, silver, bronze) write it
  2. review   - every member of the final Circle: approve / amend / object
  3. revise   - the drafters answer every review and revise
  4. vote     - the final Circle approves or objects
  5. ratify   - every participant, Circle by Circle (each sees only the
                document), approves or objects

Every call sees only its own Circle, like simulate_agents_demo.py. Works on a
finished demo fractal; nothing is written to the database. The result is
saved as data/synthesis/fractal_<id>.json, which the app shows at
/api/v1/fractals/<id>/document (linked from the tree view).

    python3 scripts/simulate_synthesis.py <fractal_id> [--seed <seed, for older runs>]
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import random
import subprocess
import sys
import time

import simulate_agents_demo as sim

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "synthesis")
MEDAL = {"1": "gold", "2": "silver", "3": "bronze"}
SECTIONS = [("principles", "Principles"), ("structure", "Structure"),
            ("first_steps", "First steps"), ("risks", "Risks and open questions")]


def sql(query: str) -> list:
    out = subprocess.run(["docker", "exec", "fractal_db", "psql", "-U", "fractal_user", "-d", "test_fractal_db",
                          "-AtF", "\t", "-c", query], capture_output=True, text=True, check=True).stdout
    return [line.split("\t") for line in out.splitlines() if line]

# ---------------------------------------------------------------- loading the fractal


def load(fractal_id: int, seed: int):
    name, question, status = sql(f"select name, description, status from fractals where id = {int(fractal_id)}")[0]
    if status != "closed":
        sys.exit(f"Fractal {fractal_id} is {status}; run this on a finished fractal.")
    rounds = [(int(r), int(lv)) for r, lv in sql(
        f"select id, level from rounds where fractal_id = {int(fractal_id)} order by level")]

    saved = sim.load_personas(fractal_id)
    if saved:
        persona_of = saved
    else:
        if seed is None:
            sys.exit("No saved personas for this fractal; give --seed of the demo run.")
        persona_of = personas_from_seed(fractal_id, seed)

    final_round_id, final_level = rounds[-1]
    circles = sim.circle_state(final_round_id)
    if len(circles) != 1:
        sys.exit(f"The final round has {len(circles)} Circles; expected 1.")
    first_circles = sim.circle_state(rounds[0][0])
    return name, question, final_level, circles[0], first_circles, persona_of


def personas_from_seed(fractal_id: int, seed: int) -> dict:
    """Older runs saved no personas: rebuild them from the run's seed, in web_id order."""
    users = sql("select u.id, u.username, u.telegram_id from users u join fractal_members m on m.user_id = u.id "
                f"where m.fractal_id = {int(fractal_id)} and u.telegram_id like 'demo-%'")
    if not users:
        sys.exit("No demo users in this fractal (made by simulate_agents_demo.py?).")
    personas = sim.make_personas(len(users), random.Random(seed))
    persona_of = {}
    for uid, username, web_id in users:
        p = personas[int(web_id.rsplit("-", 1)[1])]
        if p["name"] != username:
            sys.exit(f"Seed {seed} does not reproduce this run ({p['name']} != {username}).")
        persona_of[int(uid)] = p
    return persona_of

# ---------------------------------------------------------------- text blocks for prompts


def circle_block(final: dict, level: int, people: list, name_of: dict) -> str:
    """The final Circle's contributions, scores and comments, as the members saw them."""
    lines = []
    for p in final["proposals"]:
        score = p["score_per_level"][level] if level < len(p["score_per_level"]) else p["total_score"]
        author = name_of.get(p["creator_user_id"], "someone from an earlier Circle")
        lines.append(f"[{p['ref']}] score in this Circle: {round(score or 0)} (rank {p['rank']} of "
                     f"{len(final['proposals'])}) - by {author}\nTitle: {p['title']}\n{p['body']}")
        here = [c for c in p["comments"] if c["group_id"] == final["group_id"]]
        earlier = [c for c in p["comments"] if c["group_id"] != final["group_id"]]
        for c in here:
            lines.append(f"  - {name_of.get(c['user_id'], 'member')}: {c['text']}")
        if earlier:
            lines.append("  Earlier Circles said:")
            for c in earlier:
                lines.append(f"  - (earlier) {c['text']}")
        lines.append("")
    return "\n".join(lines)


def doc_text(doc: dict) -> str:
    out = [f"TITLE: {doc['title']}", f"ANSWER: {doc['answer']}"]
    for key, heading in SECTIONS:
        out.append(f"\n{heading.upper()}:")
        for item in doc[key]:
            src = f" [{', '.join(item['sources'])}]" if item["sources"] else ""
            out.append(f"- {item['text']}{src}")
    out.append("\nAPPENDIX - MINORITY VIEWS:")
    out += [f"- {m['view']} (held by {m['held_by']})" for m in doc["minority_views"]]
    out.append("\nAPPENDIX - DEFINITIONS:")
    out += [f"- {d['term']}: {d['meaning']}" for d in doc["definitions"]]
    return "\n".join(out)

# ---------------------------------------------------------------- schemas


ITEM = {"type": "object", "required": ["text", "sources"],
        "properties": {"text": {"type": "string"}, "sources": {"type": "array", "items": {"type": "string"}}}}
DOC_PROPS = {
    "title": {"type": "string"},
    "answer": {"type": "string"},
    **{key: {"type": "array", "items": ITEM} for key, _ in SECTIONS},
    "minority_views": {"type": "array", "items": {"type": "object", "required": ["view", "held_by"], "properties": {
        "view": {"type": "string"}, "held_by": {"type": "string"}}}},
    "definitions": {"type": "array", "items": {"type": "object", "required": ["term", "meaning"], "properties": {
        "term": {"type": "string"}, "meaning": {"type": "string"}}}},
}
DOC_REQUIRED = list(DOC_PROPS)


def doc_problems(doc: dict, refs: set) -> list:
    errs = []
    for key, heading in SECTIONS:
        if not 2 <= len(doc[key]) <= 6:
            errs.append(f"{heading}: need 2-6 points, got {len(doc[key])}")
        for item in doc[key]:
            bad = [s for s in item["sources"] if s not in refs]
            if bad:
                errs.append(f"{heading}: unknown sources {bad}")
    words = len(" ".join([doc["answer"]] + [i["text"] for k, _ in SECTIONS for i in doc[k]]).split())
    if words > 700:
        errs.append(f"main page (answer + all points) is {words} words; it must be at most 700 - "
                    "shorten points and merge overlapping ones")
    return errs


def votes_schema(choices: list) -> dict:
    return {"type": "object", "required": ["votes"], "properties": {"votes": {"type": "array", "items": {
        "type": "object", "required": ["person", "verdict", "reason"], "properties": {
            "person": {"type": "integer"}, "verdict": {"type": "string", "enum": choices},
            "reason": {"type": "string"}}}}}}


def votes_problems(d: dict, n: int) -> list:
    got = sorted(v["person"] for v in d["votes"])
    return [] if got == list(range(1, n + 1)) else [f"need one entry per person 1..{n}, got {got}"]

# ---------------------------------------------------------------- the steps


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fractal_id", type=int)
    ap.add_argument("--seed", type=int, default=None,
                    help="only for runs without a saved persona file: the seed printed by the demo run")
    args = ap.parse_args()
    t0 = time.time()

    name, question, level, final, first_circles, persona_of = load(args.fractal_id, args.seed)
    sim.QUESTION = question or sim.QUESTION

    people = [{"user_id": m["user_id"], "persona": persona_of[m["user_id"]]} for m in final["members"]]
    name_of = {p["user_id"]: p["persona"]["name"] for c in first_circles for p in
               [{"user_id": m["user_id"], "persona": persona_of[m["user_id"]]} for m in c["members"]]}
    medal_of = {int(uid): MEDAL[place] for place, uid in final["representatives"].items()}
    drafter_ids = [int(final["representatives"][k]) for k in ("1", "2", "3") if k in final["representatives"]]
    drafters = [persona_of[u]["name"] for u in drafter_ids]

    # Number the contributions by score in this Circle
    def score(p):
        return p["score_per_level"][level] if level < len(p["score_per_level"]) else (p["total_score"] or 0)
    final["proposals"].sort(key=lambda p: -(score(p) or 0))
    for i, p in enumerate(final["proposals"], 1):
        p["ref"], p["rank"] = f"P{i}", i
    refs = {p["ref"] for p in final["proposals"]}

    roster = "\n".join(
        f"{i}) {sim.describe(p['persona'])}" + (f"  [{medal_of[p['user_id']]} representative]"
                                                 if p["user_id"] in medal_of else "")
        for i, p in enumerate(people, 1))
    context = (f"The question:\n\"{question}\"\n\nThe {len(people)} people in this final Circle:\n{roster}\n\n"
               f"Everything this Circle has - contributions ranked by its own scores, its comments:\n\n"
               f"{circle_block(final, level, people, name_of)}")
    print(f"📄 Fractal {args.fractal_id}: {name} — drafters {', '.join(drafters)}", flush=True)

    # 1. draft
    draft_schema = {"type": "object", "required": DOC_REQUIRED + ["drafting_notes"],
                    "properties": {**DOC_PROPS, "drafting_notes": {"type": "array", "items": {
                        "type": "object", "required": ["drafter", "note"], "properties": {
                            "drafter": {"type": "string"}, "note": {"type": "string"}}}}}}
    v1 = sim.claude(
        context +
        f"\nStep 4 - SYNTHESIS DRAFT. The Circle's three representatives, {', '.join(drafters)}, now write ONE "
        "joint proposal that answers the question for the whole Circle - not their own agenda. Base it on all "
        "contributions and comments above and weigh the scores: the core of the top-ranked contributions must be "
        "in it; a lower-ranked idea only goes in if the comments show real support. Combine ideas that fit "
        "together; where they conflict, decide and record the losing view under minority_views.\n"
        "Format: a one-page proposal. title; answer = the answer in at most 2 sentences; then principles, "
        "structure, first_steps, risks - each 2-6 short points of 1-2 sentences, each citing its sources as "
        "P-numbers. Main page (answer + all points) at most 500 words. Appendix: minority_views (view + who held it) and definitions "
        "of contested terms (e.g. 'unified', 'decentralised', 'freedom'). drafting_notes: one short note per "
        "drafter on where they disagreed with the other two while drafting.",
        draft_schema, lambda d: doc_problems(d, refs), "draft")

    # 2. review
    review = sim.claude(
        context + "\nDRAFT PROPOSAL by the representatives:\n\n" + doc_text(v1) +
        f"\n\nStep 5 - REVIEW. Each of the {len(people)} people reads the draft from their own point of view "
        "(the representatives too, as individuals) and gives a verdict: approve, amend (they can live with it "
        "only if something specific changes) or object (it misrepresents the Circle or is wrong). reason = 1-3 "
        "sentences; for amend, say exactly what should change.",
        votes_schema(["approve", "amend", "object"]), lambda d: votes_problems(d, len(people)), "review")

    reviews_text = "\n".join(
        f"- {people[v['person'] - 1]['persona']['name']}: {v['verdict'].upper()} - {v['reason']}"
        for v in sorted(review["votes"], key=lambda v: v["person"]))

    # 3. revise
    revise_schema = {"type": "object", "required": DOC_REQUIRED + ["responses"],
                     "properties": {**DOC_PROPS, "responses": {"type": "array", "items": {
                         "type": "object", "required": ["person", "response"], "properties": {
                             "person": {"type": "string"}, "response": {"type": "string"}}}}}}
    v2 = sim.claude(
        context + "\nDRAFT PROPOSAL:\n\n" + doc_text(v1) + "\n\nREVIEWS from the Circle:\n" + reviews_text +
        f"\n\nStep 6 - REVISE. {', '.join(drafters)} revise the proposal to answer the reviews. Adopt amendments "
        "that keep it faithful to the Circle; where a request is declined, move the view to minority_views. "
        "It must stay ONE page: an amendment replaces or tightens existing text, it does not just add to it - "
        "merge overlapping points, 2-6 points per section, main page at most 500 words, cited P-numbers. responses: one entry per reviewer who "
        "asked for a change or objected, saying in 1-2 sentences what was done.",
        revise_schema, lambda d: doc_problems(d, refs), "revise")

    # 4. the final Circle votes
    vote = sim.claude(
        context + "\nFINAL PROPOSAL:\n\n" + doc_text(v2) + "\n\nREVIEWS of the draft:\n" + reviews_text +
        f"\n\nStep 7 - VOTE. Each of the {len(people)} people votes approve or object on the final proposal, "
        "privately and honestly. reason = one sentence.",
        votes_schema(["approve", "object"]), lambda d: votes_problems(d, len(people)), "final vote")

    # 5. every participant, Circle by Circle, sees only the document
    def ratify(circle):
        members = [{"persona": persona_of[m["user_id"]]} for m in circle["members"]]
        roster = "\n".join(f"{i}) {sim.describe(m['persona'])}" for i, m in enumerate(members, 1))
        res = sim.claude(
            f"The question:\n\"{question}\"\n\nThe {len(members)} people in this Circle:\n{roster}\n\n"
            "After all rounds, the final Circle wrote and approved this answer:\n\n" + doc_text(v2) +
            "\n\nRATIFICATION. Each person reads it and votes approve or object, from their own point of view: "
            "do they accept this as the group's answer? reason = one sentence.",
            votes_schema(["approve", "object"]), lambda d: votes_problems(d, len(members)),
            f"ratify Circle {circle['group_id']}")
        return {"group_id": circle["group_id"], "votes": [
            {"name": members[v["person"] - 1]["persona"]["name"], "verdict": v["verdict"], "reason": v["reason"]}
            for v in sorted(res["votes"], key=lambda v: v["person"])]}

    with cf.ThreadPoolExecutor(max_workers=len(first_circles)) as ex:
        ratification = sorted(ex.map(ratify, first_circles), key=lambda c: c["group_id"])

    # ---------------------------------------------------------------- save
    def named(votes):
        return [{"name": people[v["person"] - 1]["persona"]["name"],
                 "medal": medal_of.get(people[v["person"] - 1]["user_id"]),
                 "verdict": v["verdict"], "reason": v["reason"]}
                for v in sorted(votes, key=lambda v: v["person"])]

    final_votes = named(vote["votes"])
    all_votes = [v for c in ratification for v in c["votes"]]
    result = {
        "fractal_id": args.fractal_id,
        "fractal_name": name,
        "question": question,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "model": sim.MODEL,
        "simulated": True,
        "circle_id": final["group_id"],
        "drafters": [{"name": persona_of[u]["name"], "medal": medal_of[u]} for u in drafter_ids],
        "document": {k: v2[k] for k in DOC_REQUIRED},
        "sources": [{"ref": p["ref"], "proposal_id": p["id"], "title": p["title"],
                     "author": name_of.get(p["creator_user_id"], "—"), "score": round(score(p) or 0)}
                    for p in final["proposals"]],
        "process": {
            "draft": {k: v1[k] for k in DOC_REQUIRED},
            "drafting_notes": v1["drafting_notes"],
            "reviews": named(review["votes"]),
            "responses": v2["responses"],
        },
        "final_vote": {"approve": sum(v["verdict"] == "approve" for v in final_votes),
                       "total": len(final_votes), "votes": final_votes},
        "ratification": {"approve": sum(v["verdict"] == "approve" for v in all_votes),
                         "total": len(all_votes), "circles": ratification},
    }
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, f"fractal_{args.fractal_id}.json")
    with open(path, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(f"\n✅ Final Circle: {result['final_vote']['approve']}/{result['final_vote']['total']} approve · "
          f"all participants: {result['ratification']['approve']}/{result['ratification']['total']} approve")
    print(f"   Saved {os.path.normpath(path)} in {(time.time() - t0) / 60:.1f} min")
    print(f"   Document: https://fractal.ia-ai.se/api/v1/fractals/{args.fractal_id}/document")


if __name__ == "__main__":
    sys.exit(main())
