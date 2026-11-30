"""Match excerpts against the scanner's saved page text and RSS summary."""
import re
import unicodedata
from collections import Counter
from pathlib import Path


def _normalize(text):
    text = unicodedata.normalize("NFKC", text).translate(str.maketrans("\u2018\u2019\u201c\u201d", "''\"\""))
    text = "".join("-" if unicodedata.category(ch) == "Pd" or ch == "\u2212" else ch for ch in text)
    return " ".join(text.casefold().split())


SPEAKER_WINDOW = 200          # the speaker's name must appear within this many characters before the quote, in the same text
SPEAKER_AFTER = 80            # or this close after it ('...,' said Ada Builder)
BYLINE_ZONE = 1000            # or, for the page's own author, in the first this-many characters of the saved page (the byline)
MAX_SNAPSHOT_CHARS = 200_000

_BOUNDARY_CHARS = 60
UNKNOWN_SPEAKER = "\u00a7"       # util.html_to_text starts each heading line with this
_NAME_PARTICLES = {"van", "von", "de", "del", "della", "der", "den", "da", "di", "du", "le", "la", "bin", "ibn", "al", "st."}
_TIMESTAMP = r"[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?"
_TIME_MARK = rf"(?:\({_TIMESTAMP}\)|\[{_TIMESTAMP}\]|{_TIMESTAMP})"
_EDGE_TIMESTAMP = re.compile(
    rf"^(?P<leading>{_TIME_MARK})(?![0-9])"
    rf"|^[^:]*?(?P<trailing>{_TIME_MARK})(?=\s*(?:\([^()]*\)\s*)?(?::|$))")
_ROLE_NOTES = re.compile(r"(?:\s*\((?:guest|host|co-host|interviewer|moderator)\))+$", re.IGNORECASE)
_SUMMARY_NOTE = re.compile(r"\s*\([^()]*\)$")
_BRACKETED_LABEL = re.compile(r"^([^()\[\]{}]+)[(\[{].*[)\]}]\s*(?::|$)")


def turn_labels(text, *, summary=False):
    """Map boundary line indices to the start of speech and a normalized speaker name, if shaped like one."""
    boundaries = {}
    notes = _SUMMARY_NOTE if summary else _ROLE_NOTES
    for i, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if not line:
            continue                  # a blank line never changes who is speaking (labels often sit on their own line)
        if line.startswith(UNKNOWN_SPEAKER):
            boundaries[i] = (len(line), None)       # a heading: ends the turn, credits nobody, whatever its length
            continue
        colon = line.find(":", 0, _BOUNDARY_CHARS)
        if len(line) > _BOUNDARY_CHARS and colon == -1:
            # A name followed by a long bracket note can still end the previous turn.
            bracketed = _BRACKETED_LABEL.match(line) if not summary else None
            if bracketed and valid_speaker(" ".join(bracketed[1].split())):
                boundaries[i] = (len(line), None)
            continue
        timestamp = _EDGE_TIMESTAMP.match(line) if colon != -1 else None
        if timestamp:
            # Colons inside a timestamp are part of the label.
            start, end = timestamp.span(timestamp.lastgroup)
            colon = line.find(":", end, _BOUNDARY_CHARS)
        label = line if colon == -1 else line[:colon]
        if timestamp:
            label = label[:start] + label[end:]
        label = " ".join(notes.sub("", label.rstrip()).split())
        speech_start = len(line) if colon == -1 else colon + 1
        boundaries[i] = (speech_start, _normalize(label) if valid_speaker(label) else None)
    return boundaries


def _creditable_labels(boundaries, minimum=5):
    counts = Counter(label for _, label in boundaries.values() if label is not None)
    return {label: count for label, count in counts.items() if count >= minimum}


def _enough_creditable_labels(creditable):
    return len(creditable) >= 2 and sum(creditable.values()) >= 20


def _has_turns(boundaries, creditable):
    if not _enough_creditable_labels(creditable):
        return False
    labels = [label for _, label in boundaries.values() if label in creditable]
    return sum(first != second for first, second in zip(labels, labels[1:])) >= 10


def has_turns(boundaries):
    return _has_turns(boundaries, _creditable_labels(boundaries))


def summary_has_turns(text):
    """Keep the existing feed-summary guard for sources without a transcript snapshot."""
    return len(_creditable_labels(turn_labels(text, summary=True), minimum=1)) >= 2      # any two labelled names


def _summary_names_other_speaker(text, speaker):
    """Fail closed: any colon that could end a speaker label must end with the speaker's own full name
    (an optional bracket note such as "(guest)" is allowed). Clock times and URL schemes are ignored."""
    name = _normalize(speaker)
    for match in re.finditer("[:\uff1a]", text):
        before, after = text[:match.start()], text[match.end():]
        if (after.startswith("//") and re.search(r"(?i)\bhttps?$", before)) or (re.search(r"\d$", before) and re.match(r"\d", after)):
            continue
        label = _normalize(_SUMMARY_NOTE.sub("", before.split("\n")[-1].rstrip()))
        # the label is the whole line before the colon, or the speaker's name right after the end of a sentence
        # (a period counts only after a word of four or more letters, so initials and "Jr." never end a sentence)
        if label != name and not re.search(rf"(?:[!?;\"\u201d)]|[^\W\d_]{{4}}\.)\s{re.escape(name)}$", label):
            return True
    return False


def _summary_ok(text, speaker, item):
    return (isinstance(text, str) and not item.get("summary_has_turns") and not summary_has_turns(text)
            and not _summary_names_other_speaker(text, speaker))


def _quote_after_own_label(excerpt, speaker, text):
    """In a summary the quote must start within SPEAKER_WINDOW characters after the speaker's own "Name:" label,
    before any later colon."""
    hay, name = _normalize(text), _normalize(speaker)
    for qs, _ in _find(_normalize(excerpt), hay):
        colon = max(hay.rfind(":", 0, qs), hay.rfind("\uff1a", 0, qs))
        if colon != -1 and qs - colon <= SPEAKER_WINDOW and re.search(rf"(?<!\w){re.escape(name)}(?:\s*\([^()]*\))?\s*$", hay[:colon]):
            return True
    return False


def _starts_with_name(text):
    """True when text opens like a person's name (two or more capitalised words, particles allowed between them).
    That is how an inline label such as "<b>Sam Lee</b> words" reads once markup is gone, so it fails closed."""
    words = re.findall(r"[^\s]+", text)[:6]
    if len(words) < 2 or not words[0][:1].isupper():
        return False
    for word in words[1:]:
        if word[:1].isupper():
            return True
        if word.casefold() not in _NAME_PARTICLES:
            return False
    return False


def quote_in_turn(excerpt, speaker, text):
    """Match one speech line before the last two speech turns, without another creditable name in between."""
    boundaries = turn_labels(text)
    creditable = _creditable_labels(boundaries)
    name = _normalize(speaker)
    if name not in creditable or not _has_turns(boundaries, creditable):
        return False
    lines = [line.strip() for line in text.splitlines()]
    ends = list(boundaries)[1:] + [len(lines)]
    speech_turns = [(i, start, end, label) for (i, (start, label)), end in zip(boundaries.items(), ends)
                    if label in creditable and (lines[i][start:].strip() or any(lines[i + 1:end]))]
    other_names = creditable.keys() - {name}
    needle = _normalize(excerpt)
    for i, start, end, label in speech_turns[:-2]:
        if label != name:
            continue
        for j in range(i, end):
            if _starts_with_name(lines[j][start:] if j == i else lines[j]):
                break                 # a line in this turn opens with a name: it may be someone else's inline label
            line = _normalize(lines[j])
            offset = len(_normalize(lines[i][:start])) if j == i else 0
            matches = _find(needle, line[offset:])
            if matches:
                through_quote = _normalize(" ".join(lines[i:j] + [line[:offset + matches[0][1]]]))
                if not any(_find(other, through_quote) for other in other_names):
                    return True
                break
    return False


def _find(needle, hay):
    """Spans of whole-word matches of the normalized needle in the normalized haystack."""
    return [m.span() for m in re.finditer(rf"(?<!\w){re.escape(needle)}(?!\w)", hay)] if needle else []


def quote_found(excerpt, text):
    if not isinstance(excerpt, str) or not isinstance(text, str):
        return False
    return bool(_find(_normalize(excerpt), _normalize(text)))


def quote_near_speaker(excerpt, speaker, text, window=SPEAKER_WINDOW, after=SPEAKER_AFTER):
    """True when the quote appears and the speaker's name appears within `window` characters of it, in this one text.
    A name that only appears in the page header or a byline far from the quote does not count."""
    if not all(isinstance(x, str) for x in (excerpt, speaker, text)):
        return False
    hay = _normalize(text)
    names = _find(_normalize(speaker), hay)
    # a name inside the quote itself ("Boris Cherny says ...") is someone talking about him, not him talking
    return any((ne <= qs and ne > qs - window) or (ns >= qe and ns < qe + after)
               for qs, qe in _find(_normalize(excerpt), hay) for ns, ne in names)


def valid_excerpt(excerpt):
    return isinstance(excerpt, str) and len(excerpt) <= 300 and 0 < len(excerpt.split()) <= 25


def valid_speaker(speaker):
    """A person's name as printed on the page: 2 to 6 words, at most 80 characters, only letters, single spaces,
    apostrophes, periods and hyphens (so it can't carry a link, markup or a line break into latest.md)."""
    return (isinstance(speaker, str) and len(speaker) <= 80 and speaker == " ".join(speaker.split())
            and 2 <= len(speaker.split()) <= 6 and all(ch.isalpha() or ch in " .'-\u2019" for ch in speaker))


MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december")


def date_forms(iso):
    """Common ways a page prints a date: 2026-11-18, November 18, 2026, Nov 18, 2026, Nov. 18, 2026, 18 November 2026, 11/18/2026."""
    y, m, d = (int(x) for x in iso.split("-"))
    full, short = MONTHS[m - 1], MONTHS[m - 1][:3]
    return {iso, f"{full} {d}, {y}", f"{short} {d}, {y}", f"{short}. {d}, {y}", f"{d} {full} {y}", f"{d} {short} {y}",
            f"{m}/{d}/{y}", f"{m:02d}/{d:02d}/{y}", f"{full} {d:02d}, {y}", f"{short} {d:02d}, {y}"}


def date_on_item(iso, item, pages):
    """The original publication date appears near the top of the item's saved page, or equals the feed entry's date."""
    try:
        forms = date_forms(iso)
    except (ValueError, IndexError, AttributeError):
        return False
    if str((item or {}).get("published") or "")[:10] == iso:
        return True
    # only the page's top (where the byline and date sit), so a date mentioned in the body can't pass as the post's own
    page = _texts({"snapshot": item.get("snapshot")}, pages) if item and item.get("snapshot") else []
    return bool(page) and any(quote_found(f, page[0][:BYLINE_ZONE]) for f in forms)      # the saved page only, never the summary


def _texts(item, pages):
    out = []
    try:
        if item and item.get("snapshot"):
            path = Path(item["snapshot"]).resolve()
            if not path.is_relative_to(pages.resolve()) or not path.is_file():
                return []
            with path.open(encoding="utf-8") as f:
                out.append(f.read(MAX_SNAPSHOT_CHARS))
        if item and isinstance(item.get("summary"), str):
            out.append(item["summary"][:1500])
    except (OSError, ValueError, RuntimeError, TypeError):
        pass
    return out


def in_byline(speaker, page_text, zone=BYLINE_ZONE):
    return isinstance(speaker, str) and isinstance(page_text, str) and bool(_find(_normalize(speaker), _normalize(page_text[:zone])))


def is_source_person(speaker, source_name):
    """The speaker is the person the source is named after (e.g. 'Armin Ronacher' for the source 'Armin Ronacher')."""
    return valid_speaker(speaker) and isinstance(source_name, str) and bool(_find(_normalize(speaker), _normalize(source_name)))


def matches_item(excerpt, item, pages, speaker=None, byline_ok=False):
    """Match takes using transcript turns or the source's proximity and byline rules."""
    if not item or not valid_excerpt(excerpt):
        return False
    texts = _texts(item, pages)
    if speaker is None:
        return any(quote_found(excerpt, t) for t in texts)
    if not texts or not valid_speaker(speaker):
        return False
    text = texts[0]
    if item.get("transcript") is True:
        return bool(item.get("snapshot") and quote_in_turn(excerpt, speaker, text))
    if item.get("snapshot"):
        # texts[1], when present, is the RSS summary: it gets the same other-speaker checks as a summary-only take.
        summary = texts[1] if len(texts) > 1 else None
        return quote_near_speaker(excerpt, speaker, text) or bool(
            byline_ok and in_byline(speaker, text) and quote_found(excerpt, text)) or bool(
            summary is not None and _summary_ok(summary, speaker, item) and _quote_after_own_label(excerpt, speaker, summary))
    # a summary backs a take only as the speaker's own labelled words ("Ada Builder: ...")
    return (is_source_person(speaker, item.get("source")) and _summary_ok(text, speaker, item)
            and _quote_after_own_label(excerpt, speaker, text))


HTTPS_LINK = re.compile(r"^https://[^\"'<>@/\s]+(?:/[^\"'<>\s]*)?$")      # the same shape mcp/server.mjs httpsOnly() accepts


def https_link(url):
    return isinstance(url, str) and len(url) <= 500 and all(0x21 <= ord(ch) <= 0x7e for ch in url) and bool(HTTPS_LINK.match(url))
