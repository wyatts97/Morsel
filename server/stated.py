"""Foods whose calories you give yourself: "4 pieces of wheat bread 70 calories each, 2 slices of cheese 60 calories each".

These are read with plain rules, not the AI: it is instant, and the arithmetic (4 x 70 = 280) is always right.
split() returns those foods plus whatever is left over ("and a banana") for the AI. When a message could be read
more than one way it returns None, and the whole message goes to the AI instead.
"""
import re
from typing import NamedTuple

MEALS = ("breakfast", "lunch", "dinner", "snack")
MAX_KCAL = 10000

_WORD_NUMS = {"a couple of": 2, "a couple": 2, "half a dozen": 6, "a dozen": 12, "half an": 0.5, "half a": 0.5,
              "half": 0.5, "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
              "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "dozen": 12}
_NUM = r"(?:\d+\s+\d/\d|\d/\d|\d+(?:\.\d+)?|\.\d+|" + "|".join(_WORD_NUMS) + r")(?!\s+and\b)"  # "half and half" is a food

# Units that count things: "4 pieces ... 70 calories each" is 4 x 70.
_COUNTED = {"slice", "piece", "cup", "tbsp", "tablespoon", "tsp", "teaspoon", "can", "bottle", "bar", "packet", "pack",
            "package", "pouch", "bag", "box", "container", "carton", "jar", "serving", "scoop", "bowl", "plate",
            "glass", "strip", "stick", "patty", "link", "handful", "stalk", "wedge", "square"}
# Units that measure: 200 g at "70 calories each" makes no sense, only "per 100 g" or "per oz" does.
_MEASURED = {"g": "g", "gram": "g", "ml": "ml", "milliliter": "ml", "millilitre": "ml", "oz": "oz", "ounce": "oz",
             "lb": "lb", "pound": "lb", "kg": "kg"}
_PLURALS = {"patties": "patty", "boxes": "box", "glasses": "glass", "pouches": "pouch"}
_UNIT = "(?:" + "|".join(sorted([u + "s?" for u in (*_COUNTED, *_MEASURED)] + [*_PLURALS], key=len, reverse=True)) + ")"
_ANY_ONE = {"piece", "slice", "one", "item", "unit"}  # "4 pieces of bread, 70 calories per slice"

_CALS = r"(?:calories|calorie|kilocalories|kcals?|cals?)\b\.?"
_EXPR = re.compile(rf"(?<![\w./])(?P<n>\d{{1,5}}(?:\.\d+)?)(?P<hyphen>\s*-\s*|\s*)(?:total\s+)?(?P<word>{_CALS})", re.I)
_EACH = re.compile(r"\s*,?\s*(?:/\s*|for\s+)?(?:each|ea|apiece|a\s?piece|every)\b\.?(?:\s+(?:one|piece|slice)\b)?", re.I)
_PER = re.compile(r"\s*,?\s*(?P<how>per|/|for\s+(?:each|every)|an?)\s*(?P<n>\d+(?:\.\d+)?)?\s*(?P<unit>[a-z]+)\b", re.I)
_TOTAL = re.compile(r"\s*,?\s*(?:(?:in\s+)?total|altogether|all\s+together|combined|in\s+all)\b", re.I)

# Messages that aren't simply "I ate this": questions, corrections, goals, workouts, ranges, other days, macros.
_NOT_FOR_US = re.compile(
    r"\?\s*$|^\s*(?:how|what|is|are|am|do|does|did|can|could|should|would|why|when|which|who)\b"
    r"|\b(?:make|change|actually|instead|remove|delete|move|edit|update|fix|correct|correction|wrong|undo|replace|not"
    r"|goal|target|limit|set|left|remaining|burn|burned|burnt|exercise|workout|ran|run|running|walk|walked|weigh"
    r"|weighed|same|usual|or|between|ago|last|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    r"|\d\s*(?:-|–|to)\s*\d+(?:\.\d+)?\s*(?:kcal|cal)"
    r"|\d\s*(?:g|grams?)\s+(?:of\s+)?(?:protein|carbs?|carbohydrates|fat|fiber|fibre|sugar|sodium)\b", re.I)

_MEAL = "(breakfast|lunch|dinner|snack)s?"
_MEAL_PHRASES = (
    re.compile(rf"^\s*(?:(?:for|at)\s+)?(?:my\s+)?{_MEAL}\s*(?:today\s*)?(?::|-|,|\bwas\b|\bis\b)", re.I),
    re.compile(rf"\b(?:for|at|as|with)\s+(?:(?:my|a|an|the|late|early|morning|afternoon|evening)\s+)*{_MEAL}\b"
               r"(?=\s*(?:$|[,.;!:]|and\b|i\b|today\b|yesterday\b|\d))", re.I),
    re.compile(rf"\b{_MEAL}\s*[.!]?\s*$", re.I),
)
_DAY = re.compile(r"\b(?:(?:earlier\s+)?today|tonight|this\s+(?:morning|afternoon|evening)|yesterday)\b", re.I)

# Small words dropped from the start of a food ("and then i had ...").
_OPENERS = re.compile(
    r"^(?:[\s,.;:()&+-]+|(?:and|plus|with|also|then|i|i've|ive|we|had|have|ate|eat|eaten|drank|got|just|log|add|"
    r"record|track|enter|put|please|some|another|so|um|uh|ok|okay|hey|of|there\s+was|for)\b)+", re.I)
# Words between a food and its calories ("bread at about 70 calories", "bread (70 calories").
_LEAD_IN = re.compile(
    r"(?:[\s,.;:()=@~–—-]|\b(?:at|for|is|was|are|were|that's|thats|that|which|it's|its|has|have|had|with|about|"
    r"around|roughly|approximately|approx|only|so|of|and|being|equals|a\s+total)\b)+$", re.I)
_LEAD_EACH = re.compile(r"\b(?:each|per|every)(?:\s+(?:one|piece|slice))?$", re.I)
# Between two foods: a comma, line break or full stop (not "Dr. Pepper" or "2 tbsp. butter"), or "and" when an
# amount follows. ("mac and cheese" and "half and half" stay whole.)
_SPLIT = re.compile(r"(?P<hard>\s*(?:[,;\n]|(?<=[\w)]{3})(?<!tbsp)(?<!\btsp)\.\s)\s*(?:and\b\s*)?)"
                    rf"|(?<!\bhalf)\s+(?:and|plus|&|\+)\s+(?={_NUM}\b)", re.I)
_LEFTOVER_FILLER = re.compile(r"^(?:please|thanks|thank you|too|total|now|that's it|thats it|[\s.,;:()!-])*$", re.I)
# "Dave's bread, 2 slices, 110 calories each": the middle part is the amount of the food before it.
_ONLY_AMOUNT = re.compile(rf"^\s*(?!an?\b){_NUM}\s*{_UNIT}\s*$", re.I)
# "the bread was 70 calories each" corrects something already logged.
_CORRECTION = re.compile(r"^\s*(?:the|that|this|those|these|it|they)\b.*\b(?:was|were|is|are)\b[^,;]*$", re.I | re.S)
_COMMENT = re.compile(r"^\s*(?:from|that|which|because|but|according|on|in)\b", re.I)


class Amount(NamedTuple):
    count: float | None   # 4, or None when no amount was given
    unit: str | None      # "piece"
    label: str            # "4 pieces"
    name: str             # "wheat bread"


def _number(s: str) -> float:
    s = " ".join(s.lower().split())
    if s in _WORD_NUMS:
        return float(_WORD_NUMS[s])
    total = 0.0
    for part in s.split():
        top, _, bottom = part.partition("/")
        total += float(top) / (float(bottom) or 1) if bottom else float(part)
    return total


def _unit(word: str) -> str:
    """'slices' -> 'slice', 'ounces' -> 'oz'."""
    w = word.lower()
    w = _PLURALS.get(w) or (w[:-1] if len(w) > 2 and w.endswith("s") and not w.endswith("ss") else w)
    return _MEASURED.get(w, w)


_AMOUNT_FIRST = re.compile(rf"^(?P<n>{_NUM})(?:\s*x\b|(?=\s*{_UNIT}\b)|(?=\s)|$)\s*(?:(?P<unit>{_UNIT})\b\.?)?\s*", re.I)
_AMOUNT_LAST = re.compile(rf"[\s,(]+(?:x\s*(?P<x>\d+)|(?P<n>\d+(?:\.\d+)?)\s*(?:x|(?P<unit>{_UNIT})))\s*\)?$", re.I)


def _amount(text: str) -> Amount:
    """'4 pieces of wheat bread' or 'wheat bread, 4 pieces' -> its count, unit and name."""
    text = _OPENERS.sub("", text).strip(" \t,.;:()-")
    m = _AMOUNT_FIRST.match(text)
    if m:
        name = text[m.end():]
    else:
        m = _AMOUNT_LAST.search(text)
        name = text[:m.start()] if m else text
    count = unit = None
    label = ""
    if m:
        count = _number(m.group("n") or m.groupdict().get("x"))
        word = m.group("unit")
        unit = _unit(word) if word else None
        label = f"{count:g} {word.lower()}" if word else f"{count:g}"
    name = re.sub(rf"^(?:{_UNIT}\s+)?of\s+", "", name.strip(" \t,.;:()-"), flags=re.I)
    name = re.sub(r"^(?:the|my|some)\s+", "", name, flags=re.I)
    if not name and unit in _COUNTED:  # "a bar, 200 calories"
        name = unit
    return Amount(count, unit, label, " ".join(name.split()))


def _chunks(text: str) -> list[str]:
    """The separate foods in a stretch of text."""
    out, pos = [], 0
    for m in _SPLIT.finditer(text):
        out.append(text[pos:m.start()])
        pos = m.end()
    foods: list[str] = []
    for c in (*out, text[pos:]):
        if _LEFTOVER_FILLER.match(c):
            continue
        if foods and _ONLY_AMOUNT.match(c) and not _amount(foods[-1]).count:
            foods[-1] += ", " + c.strip()
        else:
            foods.append(c)
    return foods


def _rate(text: str, pos: int, food: str) -> tuple[str, float, str, int]:
    """What the calories are for: ("each" | "total" | "per" | "", number, unit, end of the words read)."""
    if m := _EACH.match(text, pos):
        return "each", 1, "", m.end()
    if m := _TOTAL.match(text, pos):
        return "total", 1, "", m.end()
    if m := _PER.match(text, pos):
        unit = _unit(m.group("unit"))
        # "70 calories a slice" is a rate, but "70 calories a banana" starts the next food.
        if m.group("how").lower() not in ("a", "an") or unit in _COUNTED | {*_MEASURED.values()} or unit in _words(food):
            return "per", float(m.group("n") or 1), unit, m.end()
    return "", 1, "", pos


def _words(text: str) -> set[str]:
    return {_unit(w) for w in re.findall(r"[a-z]+", text.lower())}


def _item(a: Amount, kcal: float, how: str, per_n: float, per_unit: str) -> dict | None:
    """One food with its total calories, or None if the numbers don't fit together."""
    measured = a.unit in _MEASURED.values()
    quantity = a.label
    if how == "per" and (per_n != 1 or per_unit in _MEASURED.values()):  # "per 100 g", "per 2 cookies"
        same = per_unit == a.unit or not a.unit and per_unit in _words(a.name)
        if not a.count or not per_n or not same:
            return None
        total = kcal * a.count / per_n
        quantity = f"{a.label} at {kcal:g} kcal per {f'{per_n:g} ' if per_n != 1 else ''}{per_unit}"
    elif how in ("each", "per"):
        if how == "per" and not (per_unit in _ANY_ONE or per_unit == a.unit or per_unit in _words(a.name)
                                 or a.count in (None, 1)):
            return None  # "3 cookies, 160 calories per serving": how many servings is that?
        if measured:
            return None
        total = kcal * (a.count or 1)
        if a.count != 1:  # with no amount given, show that one was assumed
            quantity = f"{a.label or '1'} × {kcal:g} kcal"
    else:
        total = kcal
    name = a.name
    if not re.search(r"[a-z]", name, re.I) or len(name) > 80 or not 0 < total <= MAX_KCAL:
        return None
    if re.search(r"^(?:that|this|those|these|they)\b|\b(?:i|it|was|were|calories?)\b", name, re.I):  # not just a food
        return None
    return {"name": name[0].upper() + name[1:], "search": name, "quantity": quantity or None, "grams": 100,
            "estimate": {}, "kcal": round(total, 1)}


def split(text: str) -> tuple[dict, str] | None:
    """(a log_food reply with the foods whose calories were given, the rest of the message for the AI), or None."""
    t = re.sub(r"(\d),(\d{3})\b", r"\1\2", text.strip()).replace("’", "'")
    t = re.sub(r"\s*([½¼¾])", lambda m: {"½": " 1/2", "¼": " 1/4", "¾": " 3/4"}[m.group(1)], t)
    t = re.sub(r"[^\S\n]+", " ", re.sub(r"\s*\n\s*", "\n", t)).strip()
    if not _EXPR.search(t) or _NOT_FOR_US.search(t):
        return None

    meals = set()
    for rx in _MEAL_PHRASES:
        meals |= {m.group(1).lower() for m in rx.finditer(t)}
        t = rx.sub(" ", t)
    days = {m.group(0).lower() == "yesterday" for m in _DAY.finditer(t)}
    t = _DAY.sub(" ", t).strip()
    if len(meals) > 1 or len(days) > 1:  # a draft holds one meal
        return None

    items, rest, pos = [], [], 0
    exprs = list(_EXPR.finditer(t))
    for i, e in enumerate(exprs):
        if e.start() < pos:
            return None
        kcal = float(e.group("n"))
        next_start = exprs[i + 1].start() if i + 1 < len(exprs) else len(t)
        raw = t[pos:e.start()]
        before = _LEAD_IN.sub("", raw)
        lead_each = _LEAD_EACH.search(before)
        if lead_each:  # "2 slices, each 60 calories"
            before = _LEAD_IN.sub("", before[:lead_each.start()])
        before = _OPENERS.sub("", before)
        if _CORRECTION.match(_OPENERS.sub("", raw)):
            return None
        chunks = _chunks(before)
        a = _amount(chunks[-1]) if chunks else Amount(None, None, "", "")
        how, per_n, per_unit, end = _rate(t, e.end(), a.name)
        if lead_each:
            how, per_n, per_unit = "each", 1, ""

        of = re.match(r"\s*of\s+", t[end:next_start], re.I)
        if a.name and not (of and a.name == a.unit):
            # The food comes first: "4 pieces of bread 70 calories each".
            if len(chunks) > 1:
                # "a burger and a coke 800 calories", "chicken, rice, 600 calories": for one of them, or all?
                detached = "," in raw[len(raw.rstrip(" \t,")):]
                last = [m for m in _SPLIT.finditer(before)][-1]
                joined = not last.group("hard")
                if how == "total" or how == "" and (detached or joined):
                    return None
            rest += chunks[:-1]
        else:
            # The calories come first: "240 calories of chicken", "two 100-calorie yogurts".
            after = t[end:next_start]
            # (the next calories start with a number, which is what "and" needs after it to split)
            cut = _SPLIT.search(after + "1" if next_start < len(t) else after)
            if not cut and next_start < len(t):
                return None
            food = after[:cut.start()] if cut else after
            if _LEFTOVER_FILLER.match(food):
                # Only a number: fine when it just adds up what was said ("..., 400 calories total").
                if items and not a.count and not how == "each" and abs(sum(x["kcal"] for x in items) - kcal) < 1:
                    pos = end
                    continue
                return None
            rest += chunks[:-1]
            b = _amount(food)
            adjective = e.group("word").lower().rstrip(".") in ("calorie", "cal", "kcal") or "-" in e.group("hyphen")
            if a.count and not b.count:
                # "4 70-calorie slices of bread": the unit can come after. Read "slices of bread" as "1 slice(s)".
                c = _amount("1 " + food) if not a.unit else b
                unit = a.unit or c.unit
                a = Amount(a.count, unit, a.label if a.unit or not unit else f"{a.label} {food.split()[0].lower()}", c.name)
                how = how or ("each" if adjective else "")
            elif a.count:
                return None
            else:
                a = b
            end += cut.start() if cut else len(after)

        item = _item(a, kcal, how, per_n, per_unit)
        if not item:
            return None
        items.append(item)
        pos = end

    tail = t[pos:]
    if not _LEFTOVER_FILLER.match(tail) and not _COMMENT.match(tail):
        # Anything more has to be clearly another food, not a note about the last one.
        if not re.match(rf"\s*(?:[,;\n.)]|(?:and|plus|with|&|\+)\s|{_NUM}\s)", tail, re.I):
            return None
        rest += [c for c in _chunks(_OPENERS.sub("", tail)) if not _LEFTOVER_FILLER.match(c)]

    reply = {"intent": "log_food", "day_offset": -1 if True in days else 0, "meal": next(iter(meals), None),
             "items": items}
    return reply, ", ".join(" ".join(_OPENERS.sub("", c).split()) for c in rest)
