"""Keep the answer from handing the reader a URL it was never given (Task 62).

The writer sees only the answer context: retrieved chunk text, the plan and
the finding. A URL that is not in that text came from the model's priors, as
in query 2a4a9aed, which invented `revenue.wi.gov/Pages/SLF/assessors.aspx`
(a dead page) for an assessor lookup. Such a link looks authoritative and is
the worst kind of wrong, so it is cut back to the bare site name, which keeps
the sentence readable and points somewhere real:

* ``[label](https://host/path)`` not in the context: the link is dropped;
  the label stays, or becomes ``host`` when the label is itself the URL.
* a bare ``https://…``, ``www.…`` or ``host.tld/path`` not in the context:
  replaced by ``host``.

A URL that does appear in the context is left alone, as is a bare host with
no path ("revenue.wi.gov"). Email addresses and phone numbers are NOT edited
(rewriting contact details mid-sentence does more harm than good); they are
reported by :func:`ungrounded_contacts` so they can be logged and reviewed.

Pure and idempotent: it runs on each streamed fragment and again on the
persisted answer, and a second pass changes nothing.
"""

from __future__ import annotations

import re

_TLDS = r"(?:gov|com|org|net|edu|us|info|io)"
# One regex, two alternatives, so a markdown link is consumed whole and its
# target is never re-matched as a bare URL.
_URL_RE = re.compile(
    r"\[(?P<label>[^\]]+)\]\((?P<target>https?://[^)\s]+)\)"
    r"|(?P<bare>(?:https?://|www\.)[^\s<>()\[\]]+"
    rf"|(?<![@\w.\-/])[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\.{_TLDS}/[^\s<>()\[\]]*)",
    re.IGNORECASE,
)
# Schemes we allow a markdown link or image destination to use. Anything
# else, and any protocol-relative `//host/...` destination, is treated as an
# untrusted URL the writer invented: markdown images are reduced to their
# alt text and markdown links to their label text, so a prompt-injected
# image beacon cannot reach the browser or be persisted to chat history.
_SAFE_LINK_SCHEMES = ("http", "https", "doc", "mailto", "tel", "about")
_SCHEME_RE = re.compile(r"^(?P<scheme>[a-z][a-z0-9+.\-]*):", re.IGNORECASE)
# Markdown image or link whose destination is protocol-relative (`//host`)
# or uses a disallowed scheme. `[^\]]*` keeps the label empty-safe and the
# `(?<!\\)` guards against an escaped `[` opening a false match.
_UNSAFE_MD_LINK_RE = re.compile(
    r"(?<!\\)(?P<bang>!?)\[(?P<label>[^\]]*)\]\((?P<target>\s*(?://|[a-z][a-z0-9+.\-]*:)[^)\s]*)\s*\)",
    re.IGNORECASE,
)
# Reference-style link definitions (`[id]: dest ...`). We rewrite only the
# destination so the definition itself remains syntactically valid markdown
# and later uses of `[id]` render as plain text.
_REF_DEF_RE = re.compile(
    r"(?m)^(?P<indent>[ ]{0,3})\[(?P<id>[^\]\n]+)\]:[ \t]+(?P<dest><[^>\n]*>|\S+)(?P<rest>[^\n]*)$"
)
# Raw `<img>` tags in markdown would be rendered as HTML if the frontend
# ever enables rehype-raw. Escape the leading `<` so they can only ever be
# displayed as literal text.
_RAW_IMG_RE = re.compile(r"<(?=\s*img\b)", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?*'\""

_EMAIL_RE = re.compile(r"\b[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?(\d{3})\)?[\s.\-]?(\d{3})[\s.\-](\d{4})(?!\d)")

# A trailing token that could still be growing into a URL. The streamer holds
# a fragment while this matches so a URL is never split across two fragments.
_OPEN_URL_RE = re.compile(r"(?:^|\s|\()(?:https?:|www\.|[\w\-]+\.[\w.\-/%?=&#]*)$", re.IGNORECASE)


def _norm(url: str) -> str:
    u = url.lower().strip()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^www\.", "", u)
    u = u.split("#", 1)[0]
    return u.rstrip("/")


def _norm_text(text: str) -> str:
    t = text.lower()
    t = re.sub(r"https?://", "", t)
    return re.sub(r"(?<![\w.])www\.", "", t)


def _host(url: str) -> str:
    return _norm(url).split("/", 1)[0].split("?", 1)[0]


def has_open_url(text: str) -> bool:
    """True when ``text`` ends in a token that may still be an unfinished URL."""
    return _OPEN_URL_RE.search(text) is not None


def guard_external_urls(answer: str, grounding_text: str) -> tuple[str, dict]:
    """Cut URLs the writer was never shown back to their host.

    Returns ``(answer, {"reduced": n, "changes": [{"from", "to"}]})``.
    """
    grounded = _norm_text(grounding_text)
    changes: list[dict] = []

    def _fix(m: re.Match) -> str:
        if m.group("target"):
            url, label = m.group("target"), m.group("label")
            if _norm(url) in grounded:
                return m.group(0)
            label_is_url = _norm(label) == _norm(url) or bool(
                re.match(r"^(?:https?://|www\.)", label.strip(), re.IGNORECASE)
            )
            to = _host(url) if label_is_url else label
            changes.append({"from": url, "to": to})
            return to

        raw = m.group("bare")
        url = raw.rstrip(_TRAILING_PUNCT)
        tail = raw[len(url) :]
        norm = _norm(url)
        if "/" not in norm or norm in grounded:
            return raw
        host = _host(url)
        changes.append({"from": url, "to": host})
        return host + tail

    guarded = _strip_unsafe_markdown(answer, changes)
    guarded = _URL_RE.sub(_fix, guarded)
    return guarded, {"reduced": len(changes), "changes": changes}


def _is_unsafe_target(target: str) -> bool:
    """True when a markdown destination is protocol-relative or non-allowlisted."""
    t = target.strip()
    # Strip the optional `<...>` destination wrapper markdown allows.
    if t.startswith("<") and t.endswith(">") and len(t) >= 2:
        t = t[1:-1].strip()
    if t.startswith("//"):
        return True
    m = _SCHEME_RE.match(t)
    if m is None:
        # No scheme: a relative or fragment target. These cannot carry data
        # off-site, and the frontend will not auto-load them as images.
        return False
    return m.group("scheme").lower() not in _SAFE_LINK_SCHEMES


def _strip_unsafe_markdown(text: str, changes: list[dict]) -> str:
    """Neutralise markdown links/images and reference defs with unsafe destinations.

    * Unsafe image ``![alt](dest)`` becomes ``alt`` (drops the autoload).
    * Unsafe link ``[text](dest)`` becomes ``text`` (drops the hyperlink).
    * Unsafe reference definition ``[id]: dest`` has its destination
      replaced with ``about:blank`` so a later ``[id]`` reference renders
      as plain text.
    * Raw ``<img ...>`` tags have their leading ``<`` escaped so they can
      never be interpreted as HTML.
    """

    def _link(m: re.Match) -> str:
        target = m.group("target")
        if not _is_unsafe_target(target):
            return m.group(0)
        label = m.group("label")
        changes.append({"from": target.strip(), "to": label})
        return label

    out = _UNSAFE_MD_LINK_RE.sub(_link, text)

    def _refdef(m: re.Match) -> str:
        dest = m.group("dest")
        if not _is_unsafe_target(dest):
            return m.group(0)
        changes.append({"from": dest.strip(), "to": "about:blank"})
        return f"{m.group('indent')}[{m.group('id')}]: about:blank{m.group('rest')}"

    out = _REF_DEF_RE.sub(_refdef, out)
    out = _RAW_IMG_RE.sub("&lt;", out)
    return out


def ungrounded_contacts(answer: str, grounding_text: str) -> list[str]:
    """Email addresses and phone numbers in ``answer`` that the context never showed."""
    grounded_emails = {e.lower() for e in _EMAIL_RE.findall(grounding_text)}
    grounded_phones = {"".join(p) for p in _PHONE_RE.findall(grounding_text)}
    found: list[str] = []
    for email in _EMAIL_RE.findall(answer):
        if email.lower() not in grounded_emails and email not in found:
            found.append(email)
    for m in _PHONE_RE.finditer(answer):
        if "".join(m.groups()) not in grounded_phones and m.group(0) not in found:
            found.append(m.group(0))
    return found
