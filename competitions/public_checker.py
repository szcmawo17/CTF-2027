"""Read only the fields used by the two public availability scenarios."""
from html.parser import HTMLParser


class PublicPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tag = self.href = None
        self.parts = []
        self.links = []
        self.fields = []
        self.rows = []
        self.row = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        if tag in ("a", "h1", "th", "td", "article", "code", "output"):
            self.tag, self.parts = tag, []
            self.href = dict(attrs).get("href")

    def handle_data(self, data):
        if self.tag:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "tr" and self.row is not None:
            self.rows.append(tuple(self.row))
            self.row = None
        if tag != self.tag:
            return
        value = " ".join("".join(self.parts).split())
        if tag == "a":
            self.links.append((value, self.href))
        elif tag in ("td", "th") and self.row is not None:
            self.row.append(value)
        else:
            self.fields.append((tag, value))
        self.tag = None
