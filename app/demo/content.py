# app/demo/content.py
"""Seeded content for the demo (plain data: edit freely, the tests check the shape).

One theme for now: "The Great Lighthouse Question". English, warm, silly, family friendly.
No real people, places or brands: every name here is made up.

Shape (see tests/test_demo_content.py, which checks ids, lengths and that nothing is empty):

    THEMES[theme_id] = {
        "id", "name", "description",
        "people":    [{"id", "name", "bio"}],                  # name starts with the first name (the Circle shows it)
        "proposals": [{"id", "title", "body"}],               # an idea somebody could write
        "comments":  [{"id", "kind", "text"}],                # kind: praise | question | joke | worry
        "opening":   {"title", "text", "captions": [...]},    # the puppet's opening, shown before the Circles form
        "summary":   [str, ...],                              # "what you just saw", plain sentences
    }

Choices (who is in the demo, which idea each person writes, which comment they leave) are made by
`pick_*` below with a `random.Random` that the caller seeds, so a run can be repeated.
"""
import random
from typing import Dict, List

DEFAULT_THEME = "lighthouse"

_PEOPLE = [
    ("barnaby", "Barnaby Tuck", "Retired ferry captain. Has never been lost, only 'creatively early'."),
    ("winifred", "Winifred Puddlesby", "Makes seventeen kinds of jam and has opinions about all of them."),
    ("ottoline", "Ottoline Fenwick", "Keeps bees. The bees keep her. It is a fair arrangement."),
    ("humphrey", "Humphrey Gale", "Amateur weather forecaster. Right about the weather roughly every second Tuesday."),
    ("dilys", "Dilys Marrow", "Runs the village library, which is one very full shelf and a comfy chair."),
    ("percival", "Percival Crump", "Magician. Can make a biscuit disappear, usually into himself."),
    ("marigold", "Marigold Spratt", "Bakes bread in the shape of the lighthouse. It leans a little. So does the lighthouse."),
    ("fergus", "Fergus Oddie", "Sings sea shanties, mostly to the seagulls. They have not complained yet."),
    ("tabitha", "Tabitha Wren", "Flies kites on windy days and sometimes the other way round."),
    ("rufus", "Rufus Plimsoll", "Swims in the sea every morning, whatever the weather, and tells everyone about it."),
    ("genevieve", "Genevieve Thistle", "Retired teacher with nine cats, all named after rivers."),
    ("cornelius", "Cornelius Bobbin", "Knits tiny woolly hats for the fishing boats. The boats look very smart."),
    ("pippa", "Pippa Larkspur", "Aged nine. Official village inspector of puddles, crabs and grown-ups."),
    ("mortimer", "Mortimer Quill", "Village poet. Will rhyme anything, including 'orange', if you give him a minute."),
    ("henrietta", "Henrietta Moss", "Gardener. Talks to her tomatoes and they talk back, she says, when it rains."),
    ("ignatius", "Ignatius Pebble", "The village taxi service: one rowing boat, one very patient donkey."),
]

_PROPOSALS = [
    ("Turn the lighthouse into a pancake cafe",
     "The top room has a wonderful view and a very round floor, which is perfect for round pancakes. Syrup on Sundays."),
    ("A library at the top of the stairs",
     "Every step up gets you one book closer to a good story. Nobody is allowed to go down until they finish a chapter."),
    ("Keep the big light, add a small disco ball",
     "Ships still need the beam. The disco ball would only switch on for birthdays and for when the football team wins."),
    ("The Lighthouse Lost-and-Found",
     "One shelf for every odd thing the tide brings in: single socks, lonely flip-flops, and the occasional message in a bottle."),
    ("A village weather station run by Humphrey",
     "He would be happy, we would have forecasts, and at least once a month he would be right. We could cheer."),
    ("Bee hotel on the balcony",
     "Ottoline says the bees would love the sea view. We could sell lighthouse honey with a little striped label."),
    ("Open it for sleepovers",
     "Twelve beds, one very long staircase, and breakfast delivered by a basket on a rope. Children go free."),
    ("The Great Kite Festival, every May",
     "The lighthouse is the tallest spot we have, so it would be the starting line. Tabitha volunteers as chief untangler."),
    ("A small museum of village mysteries",
     "Where did the church bell go? Who keeps leaving shoes on the pier? One room, one mystery, many theories."),
    ("Let the seagulls have the top floor",
     "They are going to use it anyway. We could at least put up a polite sign and some tiny curtains."),
    ("Storytelling nights by the lamp",
     "Bring a blanket and a flask. One story each, five minutes maximum, and Mortimer must not rhyme the whole thing."),
    ("A secret garden on the lower balcony",
     "Henrietta thinks tomatoes would love the salty breeze. Nobody knows how to say 'salty tomato' nicely yet, but we would learn."),
    ("The Wishing Step",
     "Step number 63 becomes the wishing step. Stand on it, say your wish, and then please keep climbing so the next person can have a go."),
    ("Swap the foghorn for a friendly tuba",
     "Fergus knows a tuba player. On foggy days the whole village would hear 'oompah' and know to stay calm and have tea."),
    ("A sea-shanty choir that practices inside",
     "The stairwell has fantastic echo. Anyone can join, even people who sing like a kettle."),
    ("Paint it in new stripes every year",
     "A vote decides the colours, and everyone gets one paintbrush. The result will be bold and probably a bit wobbly."),
    ("Lighthouse keeper for a day",
     "Anyone can book a day. You wear the hat, polish the lens and write one sentence in the big logbook."),
    ("A cosy reading nook for rainy days",
     "Beanbags, a heater, and a sign that says 'Shh, the storm is also reading'."),
    ("Run a tiny radio station from the lamp room",
     "Local news, lost-cat announcements and a weekly forecast from Humphrey, who promises to say 'maybe' more often."),
    ("An observatory for stars and crabs",
     "One telescope pointing up, one pointing down at the rock pools. Pippa will be the official crab announcer."),
    ("Make it the village post office",
     "Letters get stamped with a little lighthouse. Parcels go up by basket. Very slow, very charming."),
    ("Open-air cinema on the lawn below",
     "The lamp beam becomes the projector's friend. Bring a cushion, bring a cat, bring popcorn."),
    ("A guest book for every visitor ever",
     "Start a big book on the first floor. In fifty years it will be the most interesting thing in the village."),
    ("Teach the donkey to carry picnic baskets up the hill",
     "Ignatius says the donkey is willing but only on Wednesdays. We could build a whole picnic day around that."),
    ("A lighthouse bake sale to pay for the paint",
     "Marigold bakes the lighthouse loaf, Winifred brings the jam, and we sell it all on the pier. The paint gets paid for."),
    ("Keep it exactly as it is, but tidy the lawn",
     "Sometimes a good thing only needs a tidy front garden and a bench. We could add a small sign saying 'Hello'."),
    ("A friendly signal system for the whole village",
     "Green light means 'come for tea'. Blue means 'storm coming, bring a coat'. Pink means 'someone is baking'."),
    ("A museum of knitted boat hats",
     "Cornelius has already knitted forty-two. They are very smart and deserve a proper home with good lighting."),
    ("Let the children design the next step",
     "Ask all the children under ten for ideas, then pick the one with the most dragons. This is a scientific method."),
    ("A puppet theatre in the keeper's room",
     "The room has one wide window that works perfectly as a stage. Puppets can be made from old socks from the Lost-and-Found."),
    ("A bench-with-a-view at the very top",
     "Everyone climbs 120 steps, so everyone deserves a seat. We could write 'You made it!' on the armrest."),
    ("Hold the village meetings up there",
     "Hard to argue for long when you have just climbed 120 steps. Meetings would be very short and very kind."),
    ("Keep a night-time sky journal",
     "One person writes down what they see each night: stars, planes, one suspicious cloud. Pippa volunteers for the clouds."),
    ("Make lighthouse-shaped cookies for visitors",
     "Every visitor gets one on arrival. If you climb all the stairs you get a second one. This is a fair system."),
    ("A time capsule in the cellar",
     "Everyone puts in one object and one note to the future village. We open it in twenty years and laugh or cry, or both."),
    ("A singing weathervane on the roof",
     "It whistles a different tune depending on the wind. Fergus says he can already name six of them."),
    ("A friendly ghost, officially invited",
     "If there is a ghost, we should say hello. We would put out a small chair and a cup of tea, just in case."),
    ("A map of every shipwreck, shown as a bedtime story",
     "Not scary ones. Only the ones where everyone was rescued by an extremely brave duck."),
    ("Weekly 'complaints to the sea' hour",
     "Come and shout your troubles at the waves. The sea is a good listener and never gives advice."),
    ("Lantern walk from the village to the lighthouse",
     "Once a year, everyone carries a paper lantern up the path. By the time we arrive, it looks like a slow golden river."),
    ("A swim-and-warm-up spot for Rufus and friends",
     "A hot chocolate stand at the bottom, a bath towel rack and a bell to ring when you get out."),
    ("Teach navigation in the old workshop",
     "How to read a map, a compass and a cloud. Pippa will test everyone, and she is strict about clouds."),
    ("A fish-and-chips Friday on the pier",
     "The lighthouse beam lights the table, and the seagulls get a separate table at a respectful distance."),
    ("Name the lighthouse something nicer than 'The Lighthouse'",
     "Everyone suggests one name and we choose by vote. Early favourite: 'Sir Lamp-a-Lot'."),
    ("Let it rest: a quiet year of just looking at it",
     "Before we change anything, we could spend one season simply visiting, drawing it and listening to what it wants."),
    ("A pen-pal lighthouse in another village",
     "We send each other photos and recipes and jokes by post. They sound lovely. We have never met them."),
    ("An annual 'big stair race' with silly hats",
     "Whoever reaches the top first wins a medal made of chocolate. Whoever arrives last wins a bigger chocolate medal."),
    ("A toy boat regatta in the harbour",
     "Children build boats from bottles and cork, and the lighthouse keeper judges from above with a very serious face."),
]

_COMMENTS = [
    ("praise", "I really like this one. It made me smile before I finished reading."),
    ("praise", "Warm and sensible. Count me in."),
    ("praise", "This feels like something our village could actually do."),
    ("praise", "What a lovely idea. I can already picture it."),
    ("praise", "Simple, kind and a little bit silly. That is the best kind."),
    ("praise", "Yes please. I would come every week."),
    ("praise", "The children would adore this."),
    ("praise", "I love that it brings people together."),
    ("praise", "This one has my vote and my biscuits."),
    ("praise", "Short, clear and cheerful. Thank you for writing it."),
    ("praise", "I did not expect to like this so much, but here we are."),
    ("praise", "A good idea, and it does not need a lot of money. Lovely."),
    ("praise", "My neighbour would be thrilled. I would be too."),
    ("praise", "This is what happens when people sit in a Circle and think kindly."),
    ("praise", "I can see everybody joining in. That matters to me."),
    ("praise", "Charming. Please do not change a word."),
    ("praise", "This made my morning, honestly."),
    ("praise", "Good for grown-ups, good for kids, good for seagulls."),
    ("question", "How would we get started? Is there a small first step?"),
    ("question", "Who would look after it day to day?"),
    ("question", "Could we try it for one summer first, just to see?"),
    ("question", "What would we need to buy, and what can we borrow?"),
    ("question", "Would it work in the rain? Asking for a friend with a very small umbrella."),
    ("question", "Is there a way to include people who cannot climb the stairs?"),
    ("question", "How many volunteers would we need, roughly?"),
    ("question", "Could we ask the children what they think about this?"),
    ("question", "What happens in winter, when it gets dark early?"),
    ("question", "Would the neighbours mind the noise? Or the smell of pancakes?"),
    ("question", "Is there somebody in the village who has done something like this before?"),
    ("question", "Could this go together with one of the other ideas?"),
    ("question", "What is the nicest possible version of this, in one sentence?"),
    ("question", "Could we test it on a small scale on a Saturday?"),
    ("joke", "I support this, as long as the seagulls sign a short agreement."),
    ("joke", "Brilliant. I will bring the tea and a very long scarf."),
    ("joke", "If this goes well, I would like a small statue of myself. Just a small one."),
    ("joke", "I like it. It has the confidence of a goat on a roof."),
    ("joke", "Five stars, and one extra star for the hat."),
    ("joke", "My cat has read this and approves, which is rare."),
    ("joke", "Where do I sign? Preferably with a very large pen."),
    ("joke", "This idea is so good it has made me forgive the tide for taking my flip-flop."),
    ("joke", "I would climb 120 stairs for this. Possibly twice. Perhaps with a snack."),
    ("joke", "If it does not work, we can always blame Humphrey's forecast."),
    ("joke", "I second this, and so does my donkey, in his own way."),
    ("joke", "Please make sure there is a very small flag. I have always wanted a very small flag."),
    ("joke", "I am delighted and slightly hungry now."),
    ("joke", "A fine plan. Let us also invent a secret handshake."),
    ("joke", "Writing this down in my diary under 'good days'."),
    ("joke", "Quite sensible, which in this village is almost suspicious."),
    ("worry", "A good idea, but I wonder if it would be too much work for a few people."),
    ("worry", "I like it. I only worry a little about safety on the stairs."),
    ("worry", "Could it get too crowded? Maybe a small limit at first?"),
    ("worry", "I would want to make sure the lighthouse still does its main job: keeping boats safe."),
    ("worry", "Lovely, but is it affordable? Maybe we can start with something very small."),
    ("worry", "I like it and I am a bit nervous about the weather. Could there be a rainy-day plan?"),
    ("worry", "I wonder if we are all ready for this. Let us go slowly and kindly."),
    ("worry", "My only worry is who will clean up afterwards. Can we agree on that first?"),
    ("worry", "Good idea. Please keep it quiet at night so the neighbours can sleep."),
    ("worry", "Maybe we should ask the people who live nearest the lighthouse before we decide."),
    ("worry", "I love it, but I would like to see it written down more clearly. Maybe with a sketch."),
    ("worry", "A bit big for us right now? Perhaps a small first version would be wise."),
    ("worry", "I would like to hear from the quieter people in the village before we choose this."),
    ("worry", "I wonder how it feels in January, when it is dark, cold and muddy."),
    ("praise", "Thank you for an idea that is easy to understand. That helps a lot."),
    ("question", "Could we make a very small model first, with cardboard and glue?"),
]

_OPENING = {
    # `text` is the narration as plain words (the page text for screen readers and the fallback); the voice file and the
    # timed captions are static/demo/opening.mp3 and opening.json, made by scripts/make_demo_narration.py (edit the words THERE
    # and run it again). `captions` are the untimed lines shown, one after the other, when the voice or the timing is missing.
    "title": "Welcome to your meeting",
    "text": ("Hi, and welcome! I'm your guide. This is a Fractal Circle meeting. Everyone in the meeting is split into small "
             "Circles of about five people. In your Circle, you write one idea. Then you read the other ideas, and you rate and "
             "comment on them. Halfway through, the ideas are locked, and you pick the three people you trust most to speak for "
             "you. The most trusted people and the best ideas move on to the next Circle, and then the next, until the whole "
             "group has found its best ideas. Nobody talks over anyone, and everybody is heard. Ready? Let's meet your Circle!"),
    "captions": [
        "Hi, and welcome! I'm your guide.",
        "Everyone is split into small Circles of about five people.",
        "In your Circle, you write one idea. Then you read, rate and comment on the others.",
        "Halfway through, you pick the three people you trust most.",
        "The most trusted people and the best ideas move on to the next Circle.",
        "Ready? Let's meet your Circle!",
    ],
}

_SUMMARY = [
    "You signed up with just a name. A real meeting sends reminders by email or Telegram. Here, nothing was sent.",
    "You checked in. Only people who check in are sorted into Circles.",
    "You joined a small Circle, wrote one idea, and other people's ideas arrived. You read, rated and commented.",
    "At half time the ideas were locked and you picked the three people you trust most.",
    "The most trusted people and the best ideas moved on. You landed in the last Circle, where the best ideas of everyone meet.",
    "That is the whole method: small Circles, one idea each, trust decides who speaks for the group.",
]

THEMES: Dict[str, dict] = {
    "lighthouse": {
        "id": "lighthouse",
        "name": "The Great Lighthouse Question",
        "description": ("Our village has an old lighthouse that is not needed for ships any more. What should we do with it? "
                        "Write one idea, read the others, and help us choose. (This is a demo. Everyone here is made up, "
                        "except you.)"),
        "people": [{"id": i, "name": n, "bio": b} for i, n, b in _PEOPLE],
        "proposals": [{"id": f"p{idx:02d}", "title": t, "body": b} for idx, (t, b) in enumerate(_PROPOSALS, 1)],
        "comments": [{"id": f"c{idx:02d}", "kind": k, "text": t} for idx, (k, t) in enumerate(_COMMENTS, 1)],
        "opening": _OPENING,
        "summary": _SUMMARY,
    },
}


def theme(theme_id: str = DEFAULT_THEME) -> dict:
    return THEMES[theme_id]


# ---------------------------------------------------------------- seeded choices

def pick_people(theme_id: str, count: int, rng: random.Random) -> List[dict]:
    """`count` different people, in a repeatable random order."""
    people = list(theme(theme_id)["people"])
    if count > len(people):
        raise ValueError("the theme has fewer people than the demo needs")
    rng.shuffle(people)
    return people[:count]


def pick_proposals(theme_id: str, count: int, rng: random.Random, taken: set = frozenset()) -> List[dict]:
    """`count` different ideas, none from `taken` (a set of proposal ids)."""
    pool = [p for p in theme(theme_id)["proposals"] if p["id"] not in taken]
    if count > len(pool):
        raise ValueError("the theme has fewer ideas than the demo needs")
    rng.shuffle(pool)
    return pool[:count]


def pick_comments(theme_id: str, count: int, rng: random.Random, taken: set = frozenset()) -> List[dict]:
    pool = [c for c in theme(theme_id)["comments"] if c["id"] not in taken]
    rng.shuffle(pool)
    return pool[:count]
