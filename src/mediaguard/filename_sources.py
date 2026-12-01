import re
from urllib.parse import unquote, urlsplit

from discord import ComponentType, MessageReferenceType


ATTACHMENT_HOSTS = {"cdn.discordapp.com", "media.discordapp.net", "cdn.discord.com"}
URL = re.compile(r"https://[^\s<>\[\]()]{1,2048}", re.IGNORECASE)
LINK = re.compile(r"\[([^\[\]\n]{1,256})\]\(<?(https://[^\s<>()]{1,2048})>?\)", re.IGNORECASE)
CANDIDATE_LIMIT = 50
CONTENT_LIMIT = 6000
COMPONENT_LIMIT = 40
SOURCE_LABELS = {
    "attachment": ("Attachment filename", "Forwarded attachment filename"),
    "title": ("Attachment title", "Forwarded attachment title"),
    "embed": ("File embed", "Forwarded file embed"),
    "reference": ("Discord attachment reference", "Forwarded Discord attachment reference"),
    "reference_label": ("Attachment link label", "Forwarded attachment link label"),
    "component": ("File component", "Forwarded file component"),
}


def source_label(kind, forwarded):
    return SOURCE_LABELS[kind][1 if forwarded else 0]


def attachment_filename(url):
    if not isinstance(url, str) or len(url) > 2048:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme.lower() != "https" or parts.hostname not in ATTACHMENT_HOSTS
            or parts.username is not None or parts.password is not None or port not in (None, 443)):
        return None
    segments = parts.path.split("/")
    if (len(segments) != 5 or segments[0] or segments[1] != "attachments"
            or not all(item.isascii() and item.isdecimal() and len(item) <= 20 for item in segments[2:4])
            or not segments[4]):
        return None
    try:
        name = unquote(segments[4], errors="strict")
    except UnicodeDecodeError:
        return None
    return name or None


def _content(text):
    if not isinstance(text, str) or not text or len(text) > CONTENT_LIMIT or "/attachments/" not in text:
        return
    for label, url in LINK.findall(text):
        name = attachment_filename(url)
        if name:
            yield name, "reference"
            yield label, "reference_label"
    for url in URL.findall(text):
        name = attachment_filename(url)
        if name:
            yield name, "reference"


def references_attachment(text):
    return any(kind == "reference" for _, kind in _content(text))


def _embeds(embeds):
    for embed in list(embeds or ())[:10]:
        name = attachment_filename(getattr(embed, "url", None))
        if name:
            yield name, "embed"
            yield getattr(embed, "title", None), "embed"
        for attribute in ("image", "thumbnail", "video"):
            media = getattr(embed, attribute, None)
            for url in (getattr(media, "url", None), getattr(media, "proxy_url", None)):
                name = attachment_filename(url)
                if name:
                    yield name, "embed"


def _components(components):
    queue = list(components or ())[:COMPONENT_LIMIT]
    expanded = []
    for component in queue:
        if getattr(component, "type", None) is ComponentType.container:
            expanded.extend(list(getattr(component, "children", ()) or ())[:COMPONENT_LIMIT])
        else:
            expanded.append(component)
    for component in expanded[:COMPONENT_LIMIT]:
        kind = getattr(component, "type", None)
        if kind is ComponentType.file:
            yield getattr(component, "name", None), "component"
            yield attachment_filename(getattr(getattr(component, "media", None), "url", None)), "component"
        elif kind is ComponentType.media_gallery:
            for item in list(getattr(component, "items", ()) or ())[:10]:
                yield attachment_filename(getattr(getattr(item, "media", None), "url", None)), "component"


def _source(item):
    for attachment in list(getattr(item, "attachments", ()) or ())[:CANDIDATE_LIMIT]:
        yield getattr(attachment, "filename", None), "attachment"
        yield getattr(attachment, "title", None), "title"
    yield from _embeds(getattr(item, "embeds", ()))
    yield from _components(getattr(item, "components", ()))
    yield from _content(getattr(item, "content", None))


def filename_candidates(message):
    sources = [(message, False)]
    reference = getattr(message, "reference", None)
    if reference is not None and getattr(reference, "type", None) is MessageReferenceType.forward:
        sources.extend((snapshot, True) for snapshot in list(getattr(message, "message_snapshots", ()) or ())[:10])
    candidates = []
    for item, forwarded in sources:
        for text, kind in _source(item):
            if isinstance(text, str) and text.strip() and len(text) <= 1024:
                candidates.append((text, source_label(kind, forwarded), forwarded))
                if len(candidates) >= CANDIDATE_LIMIT:
                    return candidates
    return candidates
