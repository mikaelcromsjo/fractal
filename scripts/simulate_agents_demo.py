#!/usr/bin/env python3
"""Simulate a demo Fractal with LLM agents (run on the host, not in the container).

Each Circle is simulated with one `claude -p` call per step:
  1. contribute  - every person writes one contribution (first round only)
  2. comment     - every person comments at most once on each other contribution
  3. vote        - proposal scores 1-10, comment ratings 1-3, gold/silver/bronze

A call only ever sees its own Circle: the people in it (random personas) and
the contributions/comments in that Circle. All writes go through the app's own
HTTP API, so the data is the same as a real run.

    python3 scripts/simulate_agents_demo.py [--circles 6] [--size 6] [--seed N]
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import random
import subprocess
import sys
import tempfile
import time
import urllib.request

API = "http://localhost:8030/api/v1/fractals"
QUESTION = "How to create a unified decentralized world wide organisation for freedom?"
MODEL = "sonnet"

# ---------------------------------------------------------------- personas

FIRST = ["Else", "Amara", "Kenji", "Lucía", "Tomasz", "Priya", "Oluwaseun", "Freya", "Mateo", "Aiyana",
         "Dmitri", "Fatima", "Liam", "Mei", "Kwame", "Ingrid", "Rafael", "Yuki", "Nadia", "Joon-ho",
         "Sofia", "Arjun", "Thandiwe", "Erik", "Leila", "Carlos", "Hana", "Bjorn", "Zainab", "Pierre",
         "Ana", "Tariq", "Maren", "Diego", "Ayesha", "Henrik", "Chloe", "Emeka", "Sven", "Isabela",
         "Rustam", "Grace", "Omar", "Linnea", "Tenzin", "Valentina", "Kofi", "Astrid", "Hiroshi", "Noor"]
LAST = ["Nygaard", "Okafor", "Tanaka", "Fernández", "Kowalski", "Raman", "Adeyemi", "Lindqvist", "Rossi",
        "Begay", "Volkov", "Haddad", "O'Brien", "Chen", "Mensah", "Berg", "Silva", "Sato", "Petrova", "Park",
        "Novak", "Mehta", "Dlamini", "Johansson", "Karimi", "Morales", "Kim", "Andersen", "Yusuf", "Dubois",
        "Costa", "Aziz", "Holm", "Ramírez", "Siddiqui", "Larsen", "Martin", "Eze", "Ek", "Santos"]
EDUCATION = [
    "PhD in computer science", "MSc in economics", "BA in philosophy", "law degree", "medical doctor",
    "vocational training as an electrician", "secondary school, self-taught", "MBA",
    "PhD in political science", "BSc in mechanical engineering", "MA in anthropology",
    "nursing degree", "BA in journalism", "MSc in environmental science", "teacher training",
    "PhD in sociology", "BSc in mathematics", "theology degree", "MA in international relations",
    "apprenticeship as a carpenter", "BSc in agriculture", "MFA in fine arts", "BA in history",
]
OCCUPATION = [
    "open-source developer", "union organiser", "small-business owner", "human rights lawyer",
    "farmer", "high-school teacher", "retired diplomat", "startup founder", "community nurse",
    "investigative journalist", "civil servant", "cooperative manager", "imam", "parish priest",
    "climate activist", "security researcher", "factory worker", "university lecturer", "city councillor",
    "NGO director", "artist", "logistics manager", "student", "economist at a central bank",
]
COUNTRY = ["Sweden", "Nigeria", "Japan", "Argentina", "Poland", "India", "Ghana", "Norway", "Italy",
           "USA (Navajo Nation)", "Russia", "Lebanon", "Ireland", "Taiwan", "Kenya", "Brazil", "South Korea",
           "Czech Republic", "South Africa", "Iran", "Mexico", "Denmark", "Pakistan", "France",
           "Indonesia", "Germany", "Tibet (in exile)", "Ukraine", "Egypt", "Canada"]
TEMPERAMENT = ["pragmatic", "deeply sceptical", "idealistic", "cautious", "contrarian", "warm and empathetic",
               "analytical", "impatient", "humorous", "blunt", "consensus-seeking", "visionary",
               "detail-obsessed", "suspicious of institutions", "optimistic"]
OUTLOOK = ["libertarian", "social democrat", "anarchist", "conservative", "green", "technocrat",
           "religious and community-minded", "classical liberal", "democratic socialist", "nationalist",
           "apolitical", "cyber-libertarian", "localist", "human-rights universalist"]


def make_personas(n: int, rng: random.Random) -> list:
    names = set()
    people = []
    while len(people) < n:
        name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        if name in names:
            continue
        names.add(name)
        people.append({
            "name": name,
            "age": rng.randint(19, 78),
            "education": rng.choice(EDUCATION),
            "occupation": rng.choice(OCCUPATION),
            "country": rng.choice(COUNTRY),
            "temperament": rng.choice(TEMPERAMENT),
            "outlook": rng.choice(OUTLOOK),
        })
    return people


def fixed_contributions(p: dict) -> list:
    """A persona's given contributions: "contributions" (list) or "contribution" (one)."""
    if p.get("contributions"):
        return p["contributions"]
    return [p["contribution"]] if p.get("contribution") else []


def describe(p: dict) -> str:
    if p.get("description"):
        return f"{p['name']}: {p['description']}"
    return (f"{p['name']}, {p['age']}, from {p['country']}; {p['education']}; works as {p['occupation']}; "
            f"temperament: {p['temperament']}; political outlook: {p['outlook']}")

PERSONA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "sim")


def save_personas(fractal_id: int, seed: int, persona_of: dict) -> None:
    """Keep who is who, so later steps (e.g. simulate_synthesis.py) can load it."""
    os.makedirs(PERSONA_DIR, exist_ok=True)
    with open(os.path.join(PERSONA_DIR, f"fractal_{fractal_id}_personas.json"), "w") as f:
        json.dump({"seed": seed, "personas": {str(uid): p for uid, p in persona_of.items()}},
                  f, ensure_ascii=False, indent=2)


def load_personas(fractal_id: int):
    path = os.path.join(PERSONA_DIR, f"fractal_{fractal_id}_personas.json")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return {int(uid): p for uid, p in json.load(f)["personas"].items()}

# ---------------------------------------------------------------- app API


def api(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())


def circle_state(round_id: int) -> list:
    out = subprocess.run(["docker", "exec", "fractal", "python", "scripts/sim_circle_state.py", str(round_id)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out.split("@@JSON@@", 1)[1])

# ---------------------------------------------------------------- claude calls

SYSTEM = (
    "You simulate a small deliberation Circle of real, independent people in a Fractal decision process. "
    "Each person speaks strictly from their own background, education, temperament and political outlook. "
    "They are NOT a team and did not coordinate: let them overlap, disagree, misunderstand, be blunt or naive "
    "where that fits the person. Do not make everyone polite, balanced or complementary. "
    "Write in plain English, first person, as each person would actually write."
)
MEDALS = ["gold", "silver", "bronze"]
AGENT_DIR = tempfile.mkdtemp(prefix="fractal-agents-")  # empty cwd: no project context


def claude(prompt: str, schema: dict, validate, label: str, tries: int = 3):
    last_err = None
    feedback = ""
    for attempt in range(1, tries + 1):
        t0 = time.time()
        try:
            # inside the try: a failed start (e.g. the CLI being updated) is retried too
            proc = subprocess.run(
                ["claude", "-p", "--model", MODEL, "--tools", "", "--strict-mcp-config", "--setting-sources", "",
                 "--no-session-persistence", "--system-prompt", SYSTEM,
                 "--output-format", "json", "--json-schema", json.dumps(schema)],
                input=prompt + feedback, capture_output=True, text=True, cwd=AGENT_DIR, timeout=900,
            )
            res = json.loads(proc.stdout)
            data = res.get("structured_output")
            if res.get("is_error") or data is None:
                raise ValueError(res.get("result") or proc.stderr[-500:])
            problems = validate(data)
            if problems:
                raise ValueError("; ".join(problems[:5]))
            print(f"    ✓ {label} ({time.time() - t0:.0f}s)", flush=True)
            return data
        except Exception as e:  # noqa: BLE001
            last_err = e
            feedback = (f"\n\nIMPORTANT: a previous answer to this was rejected because: {str(e)[:500]}. "
                        "Correct exactly that this time.")
            print(f"    ↻ {label} attempt {attempt} failed: {str(e)[:200]}", flush=True)
            if isinstance(e, (OSError, subprocess.TimeoutExpired)):
                time.sleep(10)
    raise RuntimeError(f"{label}: gave up after {tries} tries: {last_err}")


def people_block(people: list) -> str:
    return "\n".join(f"{i}) {describe(p['persona'])}" for i, p in enumerate(people, 1))


def proposals_block(proposals: list, people_by_uid: dict, with_comments: bool, comments_label="") -> str:
    lines = []
    for pid, p in enumerate(proposals, 1):
        author = people_by_uid.get(p["creator_user_id"])
        who = f"person {author['n']} ({author['persona']['name']})" if author else "someone from an earlier Circle"
        lines.append(f"[P{pid}] by {who}\nTitle: {p['title']}\n{p['body']}")
        if with_comments and p["comments"]:
            if comments_label:
                lines.append(comments_label)
            for c in p["comments"]:
                lines.append(f"  [{c['ref']}] {c['who']}: {c['text']}")
        lines.append("")
    return "\n".join(lines)

# ---------------------------------------------------------------- the three steps


def step_contribute(people: list, label: str) -> dict:
    n = len(people)
    schema = {"type": "object", "required": ["contributions"], "properties": {"contributions": {
        "type": "array", "items": {"type": "object", "required": ["person", "title", "body"], "properties": {
            "person": {"type": "integer"}, "title": {"type": "string"}, "body": {"type": "string"}}}}}}

    def validate(d):
        got = sorted(c["person"] for c in d["contributions"])
        return [] if got == list(range(1, n + 1)) else [f"need exactly one contribution per person 1..{n}, got {got}"]

    prompt = (
        f"The question this Circle answers:\n\"{QUESTION}\"\n\n"
        f"The {n} people in this Circle:\n{people_block(people)}\n\n"
        "Step 1 - CONTRIBUTE. Each person independently writes ONE contribution answering the question, "
        "without having seen anyone else's. A short title (max 80 characters) and a body of 3-8 sentences "
        "(max 1200 characters) in their own voice. Return exactly one contribution per person, numbered 1.."
        f"{n}."
    )
    return claude(prompt, schema, validate, f"{label} contribute")


def step_comment(people: list, proposals: list, people_by_uid: dict, label: str, final: bool) -> dict:
    n, m = len(people), len(proposals)
    schema = {"type": "object", "required": ["comments"], "properties": {"comments": {
        "type": "array", "items": {"type": "object", "required": ["person", "proposal", "text"], "properties": {
            "person": {"type": "integer"}, "proposal": {"type": "string"}, "text": {"type": "string"}}}}}}
    own = {i + 1: {f"P{j + 1}" for j, p in enumerate(proposals) if p["creator_user_id"] == pp["user_id"]}
           for i, pp in enumerate(people)}

    def validate(d):
        errs, seen = [], set()
        for c in d["comments"]:
            key = (c["person"], c["proposal"])
            if not 1 <= c["person"] <= n:
                errs.append(f"bad person {c['person']}")
            elif c["proposal"] not in {f"P{j}" for j in range(1, m + 1)}:
                errs.append(f"bad proposal {c['proposal']}")
            elif c["proposal"] in own[c["person"]]:
                errs.append(f"person {c['person']} commented on own {c['proposal']}")
            elif key in seen:
                errs.append(f"person {c['person']} commented twice on {c['proposal']}")
            seen.add(key)
        return errs

    context = ("This is a representatives' Circle: each person was chosen by their own earlier Circle. "
               "The contributions below were carried up by representatives; earlier comments are shown for context.\n\n"
               if final else "")
    prompt = (
        f"The question this Circle answers:\n\"{QUESTION}\"\n\n{context}"
        f"The {n} people in this Circle:\n{people_block(people)}\n\n"
        f"Contributions in this Circle:\n\n"
        f"{proposals_block(proposals, people_by_uid, with_comments=final, comments_label='  Earlier comments:')}\n"
        "Step 2 - COMMENT. Each person may write AT MOST ONE comment on each contribution that is not their own "
        "(never on their own). A comment is 1-3 sentences: their honest reaction, criticism, question, or "
        "their own view on how it should be done. People skip a contribution if they have nothing to add, "
        "but most comment on most. Refer to contributions as P1, P2, ..."
    )
    return claude(prompt, schema, validate, f"{label} comment")


def step_vote(people: list, proposals: list, people_by_uid: dict, label: str, final: bool) -> dict:
    n, m = len(people), len(proposals)
    medal_keys = MEDALS[:min(3, n - 1)]  # a Circle of 3 can only give gold and silver
    refs = [c["ref"] for p in proposals for c in p["comments"] if c.get("votable")]
    comment_author = {c["ref"]: c["user_id"] for p in proposals for c in p["comments"] if c.get("votable")}
    schema = {"type": "object", "required": ["votes"], "properties": {"votes": {
        "type": "array", "items": {"type": "object",
                                   "required": ["person", "proposal_scores", "comment_ratings", *medal_keys],
                                   "properties": {
                                       "person": {"type": "integer"},
                                       "proposal_scores": {"type": "object", "additionalProperties": {"type": "integer"}},
                                       "comment_ratings": {"type": "object", "additionalProperties": {"type": "integer"}},
                                       "gold": {"type": "integer"}, "silver": {"type": "integer"},
                                       "bronze": {"type": "integer"}}}}}}

    def validate(d):
        errs = []
        got = sorted(v["person"] for v in d["votes"])
        if got != list(range(1, n + 1)):
            errs.append(f"need one vote entry per person 1..{n}, got {got}")
        for v in d["votes"]:
            i = v["person"]
            if not 1 <= i <= n:
                continue
            uid = people[i - 1]["user_id"]
            for k, s in v["proposal_scores"].items():
                if k not in {f"P{j}" for j in range(1, m + 1)} or not 1 <= s <= 10:
                    errs.append(f"person {i}: bad proposal score {k}={s}")
            for k, s in v["comment_ratings"].items():
                if k not in comment_author or not 1 <= s <= 3:
                    errs.append(f"person {i}: bad comment rating {k}={s}")
            medals = [v.get(k) for k in medal_keys]
            if (None in medals or len(set(medals)) != len(medals) or i in medals
                    or any(not 1 <= x <= n for x in medals)):
                errs.append(f"person {i}: {', '.join(medal_keys)} must be different other people, got {medals}")
        return errs

    prompt = (
        f"The question this Circle answers:\n\"{QUESTION}\"\n\n"
        f"The {n} people in this Circle:\n{people_block(people)}\n\n"
        f"Contributions and comments in this Circle:\n\n"
        f"{proposals_block(proposals, people_by_uid, with_comments=True)}\n"
        "Step 3 - VOTE. Every person votes privately and honestly, from their own point of view:\n"
        "- proposal_scores: a score 1-10 for EVERY contribution that is not their own, keyed P1, P2, ... "
        "Use the whole range; people disagree.\n"
        f"- comment_ratings: 1-3 stars for EVERY comment marked with a C-number that is not their own "
        f"(keys like {refs[0] if refs else 'C1'}). Only rate C-numbered comments.\n"
        f"- {', '.join(medal_keys)}: the person numbers of {len(medal_keys)} DIFFERENT other people (never "
        "themselves) they want to represent this Circle at the next level, best first.\n"
        f"Return exactly one entry per person 1..{n}."
    )
    return claude(prompt, schema, validate, f"{label} vote")

# ---------------------------------------------------------------- one Circle, one round


def run_circle(fractal_id: int, round_id: int, group: dict, persona_of: dict, final: bool) -> None:
    gid = group["group_id"]
    label = f"Circle {gid}"
    people = [{"user_id": m["user_id"], "persona": persona_of[m["user_id"]]} for m in group["members"]]
    people_by_uid = {p["user_id"]: {"n": i, "persona": p["persona"]} for i, p in enumerate(people, 1)}
    name_of = {p["user_id"]: p["persona"]["name"] for p in people}

    proposals = group.get("proposals") or []
    if not final:
        # People with a fixed contribution (e.g. the convener) post it as is; the
        # others write theirs without seeing it.
        writers = [p for p in people if not fixed_contributions(p["persona"])]
        new = []
        if writers:
            contrib = step_contribute(writers, label)
            new = [(writers[c["person"] - 1]["user_id"], c["title"], c["body"])
                   for c in sorted(contrib["contributions"], key=lambda c: c["person"])]
        new += [(p["user_id"], c["title"], c["body"])
                for p in people for c in fixed_contributions(p["persona"])]
        for uid, title, body in new:
            r = api("POST", "/create_proposal", {
                "fractal_id": fractal_id, "group_id": gid, "round_id": round_id,
                "title": title[:300], "body": body[:2000], "creator_user_id": uid})
            proposals.append({"id": r["proposal"]["id"], "title": title, "body": body,
                              "creator_user_id": uid, "comments": []})

    # earlier comments (later rounds) are context only, not rated
    for p in proposals:
        for c in p["comments"]:
            c["ref"] = "earlier"
            c["who"] = name_of.get(c["user_id"], "someone from an earlier Circle")

    com = step_comment(people, proposals, people_by_uid, label, final)
    cnum = 0
    for c in com["comments"]:
        uid = people[c["person"] - 1]["user_id"]
        p = proposals[int(c["proposal"][1:]) - 1]
        r = api("POST", "/create_comment", {"proposal_id": p["id"], "user_id": uid, "group_id": gid,
                                            "text": c["text"][:2000]})
        cnum += 1
        p["comments"].append({"id": r["comment"]["id"], "user_id": uid, "text": c["text"],
                              "ref": f"C{cnum}", "who": name_of[uid], "votable": True})

    votes = step_vote(people, proposals, people_by_uid, label, final)
    comment_by_ref = {c["ref"]: c for p in proposals for c in p["comments"] if c.get("votable")}
    for v in votes["votes"]:
        uid = people[v["person"] - 1]["user_id"]
        for k, s in v["proposal_scores"].items():
            p = proposals[int(k[1:]) - 1]
            if p["creator_user_id"] != uid:
                api("POST", "/vote_proposal", {"proposal_id": p["id"], "voter_user_id": uid, "score": int(s)})
        for k, s in v["comment_ratings"].items():
            c = comment_by_ref[k]
            if c["user_id"] != uid:
                api("POST", "/vote_comment", {"comment_id": c["id"], "voter_user_id": uid, "vote": int(s)})
        for points, key in zip((3, 2, 1), MEDALS[:min(3, len(people) - 1)]):
            api("POST", "/vote_representative", {"group_id": gid, "round_id": round_id, "voter_user_id": uid,
                                                 "candidate_user_id": people[v[key] - 1]["user_id"],
                                                 "points": points})
    print(f"  ✅ {label}: {len(proposals)} contributions, {cnum} comments, {len(votes['votes'])} voters", flush=True)


def run_round(fractal_id: int, round_id: int, groups: list, persona_of: dict, final: bool) -> None:
    with cf.ThreadPoolExecutor(max_workers=len(groups)) as ex:
        futs = {ex.submit(run_circle, fractal_id, round_id, g, persona_of, final): g["group_id"] for g in groups}
        for f in cf.as_completed(futs):
            f.result()  # re-raise

# ---------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--circles", type=int, default=6)
    ap.add_argument("--size", type=int, default=6)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--name", default="Freedom Network (AI demo)")
    ap.add_argument("--convener", help="JSON file: a fixed participant {name, description, contributions: "
                                       "[{title, body}, ...]} who posts those and otherwise takes part")
    args = ap.parse_args()

    seed = args.seed if args.seed is not None else random.randrange(10**6)
    rng = random.Random(seed)
    n = args.circles * args.size
    run_id = f"{dt.datetime.now():%Y%m%d%H%M%S}"
    print(f"🎲 seed={seed}  people={n}  run={run_id}", flush=True)
    t_start = time.time()

    # Start date an hour ahead so the app's poller doesn't start it on its own; we start it now.
    start = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()
    fr = api("POST", "/create_fractal", {
        "name": args.name, "description": QUESTION, "start_date": start, "status": "waiting",
        "settings": {"group_size": args.size, "round_time": 1440}})["fractal"]
    fractal_id = fr["id"]
    print(f"🆕 Fractal {fractal_id}: {args.name}", flush=True)

    personas = make_personas(n, rng)
    if args.convener:
        with open(args.convener) as f:
            convener = json.load(f)
        personas[rng.randrange(n)] = convener  # takes a random seat; the app places people in Circles
    persona_of = {}
    for i, p in enumerate(personas):
        r = api("POST", f"/web_auth?fractal_id={fractal_id}",
                {"web_id": f"demo-{run_id}-{i:02d}", "display_name": p["name"]})
        persona_of[r["user_id"]] = p
    print(f"👥 {n} demo users joined", flush=True)
    save_personas(fractal_id, seed, persona_of)

    round_obj = api("POST", f"/start_fractal/{fractal_id}")["round"]
    level = 0
    while round_obj:
        groups = circle_state(round_obj["id"])
        print(f"\n🔵 Round {level + 1}: {len(groups)} circle(s) of {[len(g['members']) for g in groups]}", flush=True)
        run_round(fractal_id, round_obj["id"], groups, persona_of, final=level > 0)
        round_obj = api("POST", f"/close_round/{fractal_id}")["result"]
        level += 1

    print(f"\n🏁 Fractal {fractal_id} closed after {level} round(s) in {(time.time() - t_start) / 60:.1f} min")
    print(f"   Tree: https://fractal.ia-ai.se/api/v1/fractals/{fractal_id}/tree_view")


if __name__ == "__main__":
    sys.exit(main())
