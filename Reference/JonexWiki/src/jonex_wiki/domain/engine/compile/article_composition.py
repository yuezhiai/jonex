"""Editorial choices and the reader index produced by the article writer."""
from __future__ import annotations

from base64 import b64decode
from dataclasses import dataclass
import hashlib
import json
import re
from html import escape
from urllib.parse import quote

from jonex_wiki.domain.reading.article_links import MARKDOWN_LINK, resolve_link

PREFERENCE_PREFIX = "wiki-composition:v1\n"
INDEX_MARKER = "<!-- wiki-composition:v1 -->"
INDEX_PATH = "articles/authored/index.md"
DEFAULT_GROUP = "综合文章"
WORKFLOW = (
    ("准备", ("准备", "材料清单", "资格", "prepare", "eligibility")),
    ("申请", ("申请", "提交", "申报", "apply", "application", "submission")),
    ("审核与审批", ("审核", "审批", "批准", "复核", "review", "approval")),
    ("办理与执行", ("办理", "执行", "发放", "implementation", "execution")),
    ("归档与后续", ("归档", "续办", "跟进", "存档", "archive", "renewal", "follow-up")),
)
HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class ArticleComposition:
    directory: str = "auto"
    articles: str = "auto"
    columns: tuple[str, ...] = ()
    reader: str = ""

    def scope_instruction(self) -> str:
        if self.articles == "item":
            return ("Keep distinct actionable matters in separate complete articles. "
                    "Different evidence on the same matter belongs in the same article.")
        if self.articles == "topic":
            return ("Combine closely related matters on the same subject into one article, "
                    "with a section for each supported matter. Keep unrelated subjects separate.")
        return "Combine related subjects where sources support it."

    def presentation_instruction(self) -> str:
        if self.directory == "custom":
            layout = ("Where a section substantively covers one of these requested columns, "
                      "use its wording in an accurate title or section heading. Do not create unsupported "
                      "sections or repeat articles. Requested columns: "
                      + json.dumps(self.columns, ensure_ascii=False))
        elif self.directory == "workflow":
            layout = ("Use source-supported workflow stage wording in headings and order stages "
                      "as the work is performed.")
        elif self.directory == "topic":
            layout = "Use specific shared subject names in headings where the material supports them."
        else:
            layout = ""
        return " ".join(part for part in (layout, self.reader) if part)

    def checkpoint_identity(self) -> tuple:
        return self.directory, self.articles, self.columns, self.reader


def resolve_composition(preference: str) -> tuple[ArticleComposition, str]:
    """Read typed preferences on the existing channel and carry forward legacy text."""
    if not preference.startswith(PREFERENCE_PREFIX):
        return ArticleComposition(), preference
    try:
        value = json.loads(b64decode(preference.removeprefix(PREFERENCE_PREFIX), validate=True))
        directory = value["directory"]
        articles = value["articles"]
        columns = value["columns"]
        reader = value["reader"]
        if (directory not in {"auto", "topic", "workflow", "custom"}
                or articles not in {"auto", "item", "topic"}
                or not isinstance(columns, list)
                or len(columns) > 12 or any(not isinstance(label, str) or not label.strip()
                                            or len(label) > 40 or "\n" in label or "\r" in label
                                            for label in columns)
                or not isinstance(reader, str) or len(reader) > 500
                or (directory == "custom") != bool(columns)):
            raise ValueError("invalid encyclopedia composition")
    except (KeyError, TypeError, ValueError):
        # A pre-existing free-form preference can contain arbitrary text.
        return ArticleComposition(), preference
    return ArticleComposition(directory, articles, tuple(columns), reader), ""


def writing_scope_instruction(composition: ArticleComposition, preference: str) -> str:
    """Build the instruction for authoring only, with the writer's existing safeguards."""
    return "\n".join(part for part in (composition.presentation_instruction(), preference) if part)


def _article_groups(articles, composition: ArticleComposition):
    if composition.directory == "workflow":
        group_terms = WORKFLOW
    elif composition.directory == "custom":
        group_terms = [(name, (name.casefold(),)) for name in composition.columns]
    elif composition.directory == "topic":
        groups = {}
        for path, (title, _) in articles.items():
            label = re.split(r"\s*[:：｜|—]\s*", title, maxsplit=1)[0].strip()
            groups.setdefault(label or DEFAULT_GROUP, []).append(path)
        return groups
    else:
        return {DEFAULT_GROUP: list(articles)}

    groups = {name: [] for name, _ in group_terms}
    other = []
    for path, (_, headings) in articles.items():
        normalized = " ".join(headings).casefold()
        matches = [name for name, terms in group_terms if any(term in normalized for term in terms)]
        for name in matches:
            groups[name].append(path)
        if not matches:
            other.append(path)
    result = {name: members for name, members in groups.items() if members}
    if other:
        result.setdefault("其他条目" if result else DEFAULT_GROUP, []).extend(other)
    return result


def composed_index(files, composition: ArticleComposition) -> bytes:
    """Use the completed article headings and retain each article at one stable path."""
    articles = {}
    for path, content in sorted(files.items()):
        if not path.startswith("articles/authored/") or path.rsplit("/", 1)[-1] in {"index.md", "coverage.md"}:
            continue
        text = content.decode("utf-8", errors="replace")
        headings = HEADING.findall(text)
        title = headings[0] if headings else path.rsplit("/", 1)[-1]
        articles[path] = (" ".join(title.split()), headings)
    lines = ["# 百科目录", INDEX_MARKER, ""]
    for group, paths in _article_groups(articles, composition).items():
        if not paths:
            continue
        lines.extend([f"## {group}", ""])
        for path in paths:
            label = escape(articles[path][0]).replace("[", "&#91;").replace("]", "&#93;")
            lines.append(f"- [{label}]({quote(path.removeprefix('articles/authored/'))})")
        lines.append("")
    return ("\n".join(lines) + "\n").encode()


def read_composed_outline(published, pages):
    """Read the exact version's organized index, restricted to visible registered pages."""
    if published is None:
        return None
    try:
        index = (published / INDEX_PATH).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    if INDEX_MARKER not in index.splitlines()[:3]:
        return None
    catalog = {page["path"]: page for page in pages if page.get("path")}
    nodes = []
    for line in index.splitlines():
        if line.startswith("## "):
            title = line[3:].strip()
            topic_id = "composed-" + hashlib.sha256(title.encode()).hexdigest()[:20]
            nodes.append({"id": topic_id, "kind": "section", "title": title, "description": "",
                          "order": len(nodes) + 1, "entries": [], "children": []})
        elif nodes and (link := MARKDOWN_LINK.search(line)) and line.startswith("- "):
            path = resolve_link(INDEX_PATH, link.group(2))
            if path in catalog:
                entries = nodes[-1]["entries"]
                page = catalog[path]
                entries.append({"path": path, "title": page["title"], "role": "article",
                                "category": page.get("category", ""), "note": "",
                                "order": len(entries) + 1})
    topics = [topic for topic in nodes if topic["entries"]]
    if not topics:
        return None
    covered_paths = {entry["path"] for topic in topics for entry in topic["entries"]}
    return {"version": 1, "topics": topics, "overview": "", "page_count": len(pages),
            "covered_count": len(covered_paths)}
