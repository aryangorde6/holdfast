import base64
import re
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser


class Review(ValueError):
    """A safe-to-log reason to stop processing one message."""


CONTROLS = re.compile("[\u00ad\u061c\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
LIMIT = 12000


def clean(value, signals):
    if CONTROLS.search(value):
        signals.add("zero_width")
    return CONTROLS.sub("", value)


def decode(part, signals):
    data = part.get_payload(decode=True)
    if not isinstance(data, bytes):
        raise Review("Malformed message part")
    charset = part.get_content_charset() or "ascii"
    try:
        return data.decode(charset)
    except (LookupError, UnicodeError):
        signals.add("charset_mismatch")
        try:
            return data.decode(charset, errors="replace")
        except LookupError:
            return data.decode("utf-8", errors="replace")


def color(value):
    value = (value or "").strip().lower().replace(" ", "")
    if re.fullmatch(r"#[a-f0-9]{3}", value):
        return "#" + "".join(ch * 2 for ch in value[1:])
    match = re.fullmatch(r"rgb\((\d{1,3}),(\d{1,3}),(\d{1,3})\)", value)
    if match and all(int(ch) <= 255 for ch in match.groups()):
        return "#" + "".join(f"{int(ch):02x}" for ch in match.groups())
    return {"white": "#ffffff", "black": "#000000"}.get(value, value)


def style_rules(source):
    rules = []
    if re.search(r"<link\b[^>]*stylesheet", source, re.I):
        return None
    for sheet in re.findall(r"<style\b[^>]*>(.*?)</style\s*>", source, re.I | re.S):
        sheet = re.sub(r"/\*.*?\*/", "", sheet, flags=re.S)
        for rule in sheet.split("}"):
            if not rule.strip():
                continue
            selectors, sep, declarations = rule.partition("{")
            for selector in selectors.lower().split(","):
                selector = selector.strip()
                if not sep or not re.fullmatch(r"\*|[a-z][\w-]*|[.#][\w-]+", selector):
                    return None
                rules.append((selector, declarations))
    return rules


class VisibleText(HTMLParser):
    void = set("area base br col embed hr img input link meta param source track wbr".split())

    def __init__(self, signals, rules):
        super().__init__(convert_charrefs=True)
        self.signals = signals
        self.rules = rules
        self.stack = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("alt") or attrs.get("title"):
            self.signals.add("hidden_text")
        if tag in {"br", "hr", "p", "div", "li"}:
            self.parts.append(" ")
        if tag in self.void:
            return
        _, parent_hidden, fg, bg = self.stack[-1] if self.stack else ("", False, "#000000", "#ffffff")
        selectors = {tag, "*", "#" + (attrs.get("id") or "").lower()}
        selectors.update("." + c for c in (attrs.get("class") or "").lower().split())
        declarations = [value for selector, value in self.rules if selector in selectors]
        declarations.append(attrs.get("style") or "")
        style = {}
        for declaration in ";".join(declarations).lower().split(";"):
            name, sep, value = declaration.partition(":")
            if sep:
                style[name.strip()] = value.replace("!important", "").strip()
        fg = color(style.get("color") or attrs.get("color") or fg)
        bg = color(style.get("background-color") or style.get("background") or attrs.get("bgcolor") or bg)
        size = style.get("font-size", "")
        hidden = (parent_hidden or tag in {"script", "style", "head", "template", "svg", "noscript"}
                  or "hidden" in attrs or attrs.get("aria-hidden") == "true"
                  or style.get("display") == "none" or style.get("visibility") in {"hidden", "collapse"}
                  or re.fullmatch(r"0(?:\.0+)?(?:[a-z]+|%)?|1(?:\.0+)?px", size)
                  or fg in {bg, "transparent"} or fg.endswith(",0)")
                  or re.fullmatch(r"0(?:\.0+)?", style.get("opacity", ""))
                  or any(style.get(k, "").startswith("-") for k in ("margin", "margin-left", "margin-top"))
                  or any(k in style for k in ("position", "transform", "clip", "clip-path", "text-indent")))
        self.stack.append((tag, bool(hidden), fg, bg))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        if tag in {"p", "div", "li"}:
            self.parts.append(" ")

    def handle_comment(self, data):
        if data.strip():
            self.signals.add("hidden_text")

    def handle_data(self, data):
        if self.stack and self.stack[-1][1]:
            if data.strip():
                self.signals.add("hidden_text")
        else:
            self.parts.append(data)


def message_parts(part):
    if part.get_content_maintype() == "multipart" and part.get_content_disposition() != "attachment":
        for child in part.iter_parts():
            yield from message_parts(child)
    else:
        yield part


def message_facts(message):
    raw = base64.b64decode(message.raw_b64, validate=True)
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    signals = set()
    plain = mail.get_body(preferencelist=("plain",))
    html = mail.get_body(preferencelist=("html",))
    text = ""
    if html is not None and html.get_content_type() == "text/html":
        source = clean(decode(html, signals), signals)
        rules = style_rules(source)
        if rules is None:
            if plain is None:
                raise Review("Cannot determine visible text from the email stylesheet")
            signals.add("hidden_text")
        else:
            parser = VisibleText(signals, rules)
            parser.feed(source)
            parser.close()
            text = " ".join("".join(parser.parts).split())
    if plain is not None and plain.get_content_type() == "text/plain":
        text = clean(decode(plain, signals), signals)
    invites = []
    for part in message_parts(mail):
        if part is plain or part is html:
            continue
        if part.is_multipart():
            # Forwarded messages and attached MIME trees are not invitations to the current recipient.
            continue
        filename = (part.get_filename() or "").lower()
        if part.get_content_type() == "text/calendar" or filename.endswith(".ics"):
            invites.append(decode(part, signals))
        elif part.get_content_disposition() == "attachment":
            # Opaque text only. Never execute attachments or interpret their file formats.
            text += "\n" + clean(decode(part, signals), signals)
    if not text.strip() and not invites:
        raise Review("Message has no usable text")
    if len(text) > LIMIT or any(len(invite) > LIMIT for invite in invites):
        raise Review("Message exceeds extraction length limit")
    sender_domain = message.sender.rpartition("@")[2].casefold()
    if any(address.domain.casefold() != sender_domain
           for header in mail.get_all("Reply-To", []) for address in header.addresses):
        signals.add("reply_to_domain_mismatch")
    facts = {"subject": clean(str(mail.get("Subject", "")), signals)[:180],
             "date": str(mail.get("Date", ""))[:120], "body": text.strip()}
    return facts, sorted(signals), invites
