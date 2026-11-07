"""Quote gate for ticket autopost (FLOW I3)."""
import re

MIN_QUOTE_WORDS = 6
MIN_COVERAGE = 0.6

_STOPWORDS = frozenset("""
the and for are but not you all any can had her was one our out has have his how its may new now
old see two way who did get let put say she too use that this with from they will would there
their what when where which while your been were than then them these those into onto over also
just like more most some such only very about after before because being between both does each
other should could
los las una uno unos unas del que con por para como pero más mas sus era son está esta este esto
estos estas fue han hay muy sin sobre también cuando donde entre desde hasta porque tiene tienen
todo todos todas cada otro otra otros otras ese esa eso ser sea van
""".split())


# Negations flip a sentence's meaning, so they are compared as tokens instead of being dropped
# as stopwords. Contractions (don't, won't, can't) are folded into "not" first.
_NEGATIONS = frozenset("""
not no never cannot nothing nobody none neither nor without
nunca jamás jamas sin ni tampoco nada nadie ninguno ninguna ningún
""".split())
_CONTRACTION = re.compile(r"\w+n['\u2019]t\b")


def normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def _prep(text: str) -> str:
    return _CONTRACTION.sub(" not ", text.casefold())


def _words(text: str):
    return re.findall(r"\w+", _prep(text))


def _content_tokens(text: str):
    return [t for t in _words(text) if len(t) >= 3 and t not in _STOPWORDS]


def _negated(text: str) -> bool:
    return any(w in _NEGATIONS for w in _words(text))


def grounded(sentence: str, quotes: list, sl) -> bool:
    if not quotes:
        return False
    human = [normalize(t) for t in sl.human_texts]
    nonhuman = [normalize(t) for t in sl.nonhuman_texts]
    quoted = set()
    for quote in quotes:
        nq = normalize(quote)
        if len(nq.split()) < MIN_QUOTE_WORDS:
            return False
        if not any(nq in h for h in human) or any(nq in n for n in nonhuman):
            return False
        quoted.update(_content_tokens(nq))
    if _negated(sentence) != any(_negated(q) for q in quotes):
        return False
    tokens = _content_tokens(sentence)
    if not tokens:
        return False
    return sum(t in quoted for t in tokens) / len(tokens) >= MIN_COVERAGE
