"""demo/content.py: plain data, so check its shape: unique ids, sensible lengths, enough of everything, repeatable picks."""
import random
import re

from demo import content


def theme():
    return content.theme()


def test_enough_content():
    t = theme()
    assert len(t["people"]) >= 12
    assert len(t["proposals"]) >= 40
    assert len(t["comments"]) >= 60


def test_ids_are_unique_and_titles_not_repeated():
    t = theme()
    for key in ("people", "proposals", "comments"):
        ids = [x["id"] for x in t[key]]
        assert len(ids) == len(set(ids)), key
    assert len({p["title"] for p in t["proposals"]}) == len(t["proposals"])
    assert len({c["text"] for c in t["comments"]}) == len(t["comments"])
    assert len({p["name"] for p in t["people"]}) == len(t["people"])


def test_lengths_fit_the_database_and_the_screen():
    t = theme()
    for p in t["proposals"]:
        assert 8 <= len(p["title"]) <= 100 and 20 <= len(p["body"]) <= 400, p["id"]
    for c in t["comments"]:
        assert 10 <= len(c["text"]) <= 300 and c["kind"] in ("praise", "question", "joke", "worry"), c["id"]
    for person in t["people"]:
        assert 3 <= len(person["name"]) <= 40 and len(person["name"].split()) >= 2, person["id"]   # first name first
        assert 10 <= len(person["bio"]) <= 200
    assert len(t["opening"]["text"]) < 1200 and t["opening"]["captions"]
    assert len(t["summary"]) >= 5


def test_nothing_is_empty_markup_or_a_brand():
    t = theme()
    texts = [p["title"] + p["body"] for p in t["proposals"]] + [c["text"] for c in t["comments"]] + \
            [x["name"] + x["bio"] for x in t["people"]]
    for text in texts:
        assert text.strip() and not re.search(r"[<>]|http|www\.", text)


def test_picks_repeat_with_the_same_seed_and_differ_with_another():
    a = content.pick_people("lighthouse", 11, random.Random("7:people"))
    b = content.pick_people("lighthouse", 11, random.Random("7:people"))
    c = content.pick_people("lighthouse", 11, random.Random("8:people"))
    assert [x["id"] for x in a] == [x["id"] for x in b]
    assert [x["id"] for x in a] != [x["id"] for x in c]
    assert len({x["id"] for x in a}) == 11
    ideas = content.pick_proposals("lighthouse", 11, random.Random("7:ideas"))
    assert len({x["id"] for x in ideas}) == 11


def test_picks_refuse_to_ask_for_more_than_exists():
    import pytest
    with pytest.raises(ValueError):
        content.pick_people("lighthouse", 99, random.Random(1))
    taken = {p["id"] for p in theme()["proposals"][:-1]}
    assert len(content.pick_proposals("lighthouse", 1, random.Random(1), taken)) == 1
