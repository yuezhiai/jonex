"""Editorial choices and the reader index produced by the article writer."""
from __future__ import annotations

from base64 import b64decode
from dataclasses import dataclass
import hashlib
import json
import re
from html import escape, unescape
from urllib.parse import quote

from jonex_wiki.domain.engine.compile.composition_schema import CompositionPlan, WikiContentComposition
from jonex_wiki.domain.reading.article_links import MARKDOWN_LINK, resolve_link

PLAN_PREFIX = "wiki-composition:v2\n"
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
    plan: CompositionPlan | None = None

    @classmethod
    def from_settings(cls, settings):
        return cls(settings.directory, settings.articles, tuple(settings.columns), settings.reader, settings.plan)

    def writer_identity(self):
        if not self.plan:
            return self.checkpoint_identity()
        # A navigation-only change must not invalidate reusable paragraphs.
        return [self.articles, self.reader, self.plan.object_field, self.plan.cross_source, self.plan.layout,
                self.plan.sections, sorted({self.plan.field, self.plan.secondary_field} - {""})]

    def scope_instruction(self) -> str:
        if self.articles == "source":
            return "Write one article for each supplied document. Preserve all distinct sections."
        if self.articles == "object" and self.plan:
            return ("Keep different objects separate. Group passages by the explicit object field "
                    + json.dumps(self.plan.object_field, ensure_ascii=False)
                    + (". Combine exact identifiers across documents." if self.plan.cross_source
                       else ". Keep different source documents separate."))
        if self.articles == "item":
            return ("Keep distinct actionable matters in separate complete articles. "
                    "Different evidence on the same matter belongs in the same article.")
        if self.articles == "topic":
            return ("Combine closely related matters on the same subject into one article, "
                    "with a section for each supported matter. Keep unrelated subjects separate.")
        return "Combine related subjects where sources support it."

    def presentation_instruction(self) -> str:
        if self.plan:
            template = {
                "auto": "",
                "encyclopedia": "Write a reference entry with a definition, key points and applicable boundaries.",
                "faq": "Organize supported content as questions in headings and sourced answers in paragraphs.",
                "comparison": ("When the evidence contains comparable observations, include a Markdown table "
                               "in the text of a dedicated section after the opening, with a header row, "
                               "a |---|---| separator and one row per observation. Preserve units, dates and scope. "
                               "Use only comparable facts. Do not copy a linked grid."),
                "custom": ("Use the following exact headings in this order whenever supported. "
                           "Reserve details for the matching section, even in a short article: "
                           + json.dumps(self.plan.sections, ensure_ascii=False)),
            }[self.plan.layout]
            fields = sorted({self.plan.field, self.plan.secondary_field} - {""})
            field_hint = ("When explicitly supported, include labeled lines 'field: value' in the article for "
                          + json.dumps(fields, ensure_ascii=False) + ". Never infer missing labels.") if fields else ""
            return " ".join(x for x in (template, field_hint, self.reader,
                            "Never manufacture missing facts, answers or citations. Omit unsupported sections.") if x)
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

    def checkpoint_identity(self) -> list:
        if self.plan:
            # The public manifest needs only a digest, never private rules or article overrides.
            return ["v2", hashlib.sha256(json.dumps(self.settings(), sort_keys=True).encode()).hexdigest()]
        return [self.directory, self.articles, list(self.columns), self.reader]

    def settings(self):
        return WikiContentComposition(directory=self.directory, articles=self.articles, columns=list(self.columns),
                                      reader=self.reader, plan=self.plan).dict(exclude_none=True)


def resolve_composition(preference: str) -> tuple[ArticleComposition, str]:
    """Read typed preferences on the existing channel and carry forward legacy text."""
    if preference.startswith(PLAN_PREFIX):
        raw = b64decode(preference.removeprefix(PLAN_PREFIX), validate=True)
        settings = WikiContentComposition.parse_obj(json.loads(raw))
        if not settings.plan:
            raise ValueError("Missing v2 composition plan")
        return ArticleComposition.from_settings(settings), ""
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


def _article_groups(articles, composition: ArticleComposition, topics=None):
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
        # Use a short subject from the same writing call. A repeated title
        # prefix is a safe fallback for older packets without a subject.
        from collections import Counter
        labels = {}
        prefixes = {}
        for path, (title, _) in articles.items():
            parts = re.split(r"\s*[:：｜|—·]\s*", title, maxsplit=1)
            prefixes[path] = parts[0].strip() if len(parts) == 2 else ""
        counts = Counter(prefixes.values())
        for path, prefix in prefixes.items():
            subject = (topics or {}).get(path, "")
            label = prefix if prefix and counts[prefix] > 1 else subject or prefix
            labels[path] = " ".join(label.split())[:48].strip()
        named = {name for name in labels.values() if name}
        if not named:
            return {DEFAULT_GROUP: list(articles)}
        groups = {}
        for path, name in labels.items():
            groups.setdefault(name or "其他条目", []).append(path)
        return groups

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


def field_values(text, field):
    """Only use explicit key/value pairs or a named Markdown table column."""
    key = field.casefold()
    pattern = re.compile(r"(?:^|[;；。|])\s*(?:[-*#>]+\s*)?" + re.escape(field)
                         + r"\s*[:：=]\s*([^;；。|\n]{1,200})(?=[;；。|\n]|$)", re.I)
    values = {}
    lines = text.replace("**", "").splitlines()
    column = None

    def add(raw):
        # Thousands separators inside a numeric identifier are not list delimiters.
        for part in re.split(r"[、，]|(?<!\d),|,(?!\d{3}(?:,|\b))", raw):
            value = " ".join(part.split()).strip(" *")
            if value and len(value) <= 64 and value not in {"-", "—", "待补充"}:
                values.setdefault(value, None)

    for n, line in enumerate(lines):
        for match in pattern.finditer(line):
            add(match[1])
        if "|" not in line:
            column = None
        else:
            cells = [part.strip() for part in line.strip().strip("|").split("|")]
            if n + 1 < len(lines) and re.fullmatch(r"[\s|:-]+", lines[n+1]) and "---" in lines[n+1]:
                column = next((i for i, name in enumerate(cells) if name.casefold() == key), None)
            elif column is not None and column < len(cells) and not re.fullmatch(r"[\s|:-]+", line):
                add(cells[column])
    return list(values)


UNSORTED = "待归类"


def cited_fields(path, body, composition, read_source):
    """Use the article's own evidence when the writer paraphrased a labelled field.

    Never match other parts of a linked document. Partial boundary lines are
    excluded so that a truncated label or value cannot turn into a category.
    """
    plan = composition.plan
    if not plan or not read_source:
        return {}
    fields = {key for axis, key in ((composition.directory, plan.field), (plan.secondary, plan.secondary_field))
              if axis == "field" and key}
    if not fields:
        return {}
    result = {key: {} for key in fields}
    spans = {}
    for link in MARKDOWN_LINK.finditer(body):
        span = re.search(r"[#&]span=(\d{1,12})-(\d{1,12})(?:&|$)", link[2])
        if not span:
            continue
        target = resolve_link(path, link[2])
        if target and re.fullmatch(r"sources/articles/[^/\\]+\.md", target):
            spans.setdefault(target, set()).add(tuple(map(int, span.groups())))
    for target, ranges in spans.items():
        source = read_source(target)
        if not source:
            continue
        for a, b in sorted(ranges):
            if not 0 <= a < b <= len(source):
                continue
            if a and source[a-1] != "\n" and source[source.rfind("\n", 0, a)+1:a].strip():
                edge = source.find("\n", a, b)
                if edge < 0:
                    continue
                a = edge+1
            if b < len(source) and source[b] != "\n" and source[b-1] != "\n":
                edge = source.find("\n", b)
                if source[b:edge if edge >= 0 else len(source)].strip():
                    b = source.rfind("\n", a, b)
                    if b < a:
                        continue
            for key in fields:
                result[key].update(dict.fromkeys(field_values(source[a:b], key)))
    return {key: list(values) for key, values in result.items()}


def routes(path, body, composition, subject="", source="", fields=None):
    """The preview and publication use the same priority, evidence and tie breaking."""
    plan = composition.plan
    text = MARKDOWN_LINK.sub("", body)
    title = next(iter(HEADING.findall(text)), path.split("/")[-1])
    folded = text.casefold()

    def choices(axis, field):
        if axis == "custom":
            if path in plan.pins:
                return [(name, "指定归属") for name in plan.pins[path]]
            matches = []
            for name in composition.columns:
                rule = plan.rules.get(name)
                if rule and any(term.casefold() in folded for term in rule.exclude):
                    continue
                terms = (rule.include if rule else []) or [name]
                found = next((term for term in terms if term.casefold() in folded), None)
                if found:
                    matches.append((name, "命中「" + found + "」"))
            return matches
        if axis == "field":
            values = field_values(text, field) or (fields or {}).get(field, [])
            return [(value, field + " · " + value) for value in values]
        if axis == "workflow":
            return [(name, "流程 · " + name) for name, terms in WORKFLOW if any(t in folded for t in terms)]
        if axis == "source":
            return [(name, "来源 · " + name) for name in source.split("、") if name]
        if axis == "none":
            return [("", "")]
        prefix = re.split(r"\s*[:：｜|—·]\s*", title, maxsplit=1)[0].strip()
        topic = (subject or prefix) if axis == "auto" else (prefix if prefix != title else subject or prefix)
        return [(topic, "主题 · " + topic)] if topic else []

    first = choices(composition.directory, plan.field) or [(UNSORTED, "未命中一级目录")]
    second = choices(plan.secondary, plan.secondary_field) or [(UNSORTED, "未命中二级目录")]
    if len(second) > 1:
        second = [(UNSORTED, "存在多个二级目录候选")]
    return [{"primary": " ".join(name.split())[:120], "secondary": " ".join(sub.split())[:120],
             "reason": " / ".join(x for x in (reason, hint) if x)}
            for name, reason in first[:12 if plan.multiple else 1] for sub, hint in second[:1]]


def _plan_index(files, articles, composition, topics, sources, view):
    allowed = set(view.list_entries("sources/articles/")) if (
        view is not None and "field" in (composition.directory, composition.plan.secondary)) else set()

    def read_source(target):
        return view.read_text(target) if target in allowed else None

    groups = {name: {} for name in composition.columns}
    for path in articles:
        body = files[path].decode(errors="replace")
        fields = cited_fields(path, body, composition, read_source) if allowed else {}
        for route in routes(path, body, composition, topics.get(path, ""), sources.get(path, ""), fields):
            groups.setdefault(route["primary"], {}).setdefault(route["secondary"], []).append(path)
    lines = ["# 百科目录", INDEX_MARKER, "<!-- structured -->", ""]
    for group, children in groups.items():
        if not children:
            continue
        lines.extend(["## " + escape(group).replace("[", "&#91;").replace("]", "&#93;"), ""])
        for child, members in children.items():
            if child:
                lines.extend(["### " + escape(child).replace("[", "&#91;").replace("]", "&#93;"), ""])
            for path in members:
                label = escape(articles[path][0]).replace("[", "&#91;").replace("]", "&#93;")
                lines.append(f"- [{label}]({quote(path.removeprefix('articles/authored/'))})")
            lines.append("")
    return ("\n".join(lines) + "\n").encode()


def article_sources(view, files):
    """Resolve registered source links to document labels, with no filename inference."""
    from jonex_wiki.domain.reading.article_links import authored_link_targets
    try:
        registry = json.loads(view.read_bytes("sources/registry.json"))["sources"]
        resources = json.loads(view.read_bytes("query/resources.json"))["objects"]
    except (KeyError, ValueError, OSError):
        return {}
    labels = {r["document_id"]: r.get("label") for r in resources if r.get("kind") == "document"}
    names = {f"sources/articles/{row['source_id']}.md": labels.get(row.get("document_id")) for row in registry}
    return {path: "、".join(dict.fromkeys(names[t] for t in authored_link_targets(path, data.decode(errors="replace"))
                                       if names.get(t)))
            for path, data in files.items() if path.endswith(".md") and not path.endswith("/index.md")}


def navigation_settings(composition):
    # Write only data needed to re-evaluate navigation on a human publication.
    data = composition.settings()
    data.update(reader="", articles="auto")
    data["plan"].update(layout="auto", sections=[], object_field="", cross_source=False)
    return data


def refresh_index(files, summary, view=None):
    raw = summary.get("article_navigation")
    if raw:
        comp = ArticleComposition.from_settings(WikiContentComposition.parse_obj(raw))
        files[INDEX_PATH] = composed_index(files, comp, summary.get("article_subjects"),
                                          summary.get("article_sources"), view=view)


def composed_index(files, composition: ArticleComposition, topics=None, sources=None, *, view=None) -> bytes:
    """Use the completed article headings and retain each article at one stable path."""
    articles = {}
    for path, content in sorted(files.items()):
        if not path.startswith("articles/authored/") or path.rsplit("/", 1)[-1] in {"index.md", "coverage.md"}:
            continue
        text = content.decode("utf-8", errors="replace")
        headings = HEADING.findall(text)
        title = headings[0] if headings else path.rsplit("/", 1)[-1]
        articles[path] = (" ".join(title.split()), headings)
    if composition.plan:
        return _plan_index(files, articles, composition, topics or {}, sources or {}, view)
    groups = _article_groups(articles, composition, topics)
    # Do not suppress the existing outline task if no topic could be recovered.
    fallback = composition.directory == "auto" and len(articles) > 1 and list(groups) == [DEFAULT_GROUP]
    lines = ["# 百科目录", "" if fallback else INDEX_MARKER, ""]
    for group, paths in groups.items():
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
    structured = "<!-- structured -->" in index.splitlines()[:4]
    for line in index.splitlines():
        if line.startswith("## "):
            title = line[3:].strip()
            if structured:
                title = unescape(title)
            topic_id = "composed-" + hashlib.sha256(title.encode()).hexdigest()[:20]
            nodes.append({"id": topic_id, "kind": "section", "title": title, "description": "",
                          "order": len(nodes) + 1, "entries": [], "children": []})
            current = nodes[-1]
            if structured:
                current["kind"] = "topic"
        elif structured and nodes and line.startswith("### "):
            title = unescape(line[4:].strip())
            children = nodes[-1]["children"]
            topic_id = "section-" + hashlib.sha256((nodes[-1]["id"] + title).encode()).hexdigest()[:20]
            current = {"id": topic_id, "kind": "section", "title": title, "description": "",
                       "order": len(children) + 1, "entries": [], "children": []}
            children.append(current)
        elif nodes and (link := MARKDOWN_LINK.search(line)) and line.startswith("- "):
            path = resolve_link(INDEX_PATH, link.group(2))
            if path in catalog:
                entries = current["entries"]
                page = catalog[path]
                entries.append({"path": path, "title": page["title"], "role": "article",
                                "category": page.get("category", ""), "note": "",
                                "order": len(entries) + 1})
    for node in nodes:
        node["children"] = [child for child in node["children"] if child["entries"]]
    topics = [topic for topic in nodes if topic["entries"] or topic["children"]]
    if not topics:
        return None
    covered_paths = {entry["path"] for node in topics for topic in [node, *node["children"]] for entry in topic["entries"]}
    return {"version": 1, "topics": topics, "overview": "", "page_count": len(pages),
            "covered_count": len(covered_paths)}
