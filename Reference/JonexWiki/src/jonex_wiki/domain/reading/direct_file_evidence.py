"""Locate citations from ordinary Agent shell output in a pinned publication.

This observes delivered shell output; it is not a search or reading tool.
Ambiguous locations remain unverified instead of triggering another model run.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import closing
import hashlib
import json
import re
import shlex
import sqlite3
from pathlib import Path

from jonex_wiki.adapters.authored_facts import correction_rows
from jonex_wiki.domain.engine.models.query_models import VerifiedCitation
from jonex_wiki.domain.reading.publication_source_reads import complete_source_read, numbered_file_output

_MARKDOWN_LINK = re.compile(r"(?<!!)\[[^\]\r\n]+\]\((<[^>\r\n]+>|[^\s()<>]+)\)")
_PATH_WITH_LINE = re.compile(r"(.+\.(?:md|txt))(?::|#L)([1-9][0-9]{0,8})", re.I)
_LINE_LOCATOR = re.compile(r"(?:line\s+([1-9][0-9]{0,8})|第\s*([1-9][0-9]{0,8})\s*行)", re.I)
_FINAL_SENTENCE_LOCATOR = re.compile(
    r"line\s+([1-9][0-9]{0,8}),\s*(?:the\s+)?(?:last|final)\s+sentence"
    r"|第\s*([1-9][0-9]{0,8})\s*行[，,]\s*(?:最后一(?:句|句话)|末句)", re.I,
)
_SENTENCE_END = (".", "!", "?", "。", "！", "？")
_CHAR_LOCATOR = re.compile(r"chars ([0-9]+):([0-9]+)")
_EXCERPT_ELISION = re.compile(r"[ \t]+(?:\.\.\.|…)[ \t]+")
_TABLE_ROW = re.compile(r"^\|\s*([0-9]{1,9})\s*\|")
_TABLE_BODY_IDENTITY = re.compile(r"^source_id=`([^`\r\n]+)` table_id=`([^`\r\n]+)`$", re.M)
_ROW_LOCATOR = re.compile(
    r"\brows?\s+([0-9]{1,9})(?:\s*[-–—]\s*([0-9]{1,9})|(?!\s*[-–—]))(?![0-9])"
    r"|第\s*([0-9]{1,9})(?:\s*[-–—]\s*([0-9]{1,9}))?\s*行",
    re.I,
)
_MAX_SCOPE_SOURCES = 3
_MAX_SCOPE_BYTES = 768
_MAX_SCOPE_DIGEST_BYTES = 64 * 1024
_RECENCY_PHRASE = r"最新|最近(?:上传|提交)|\b(?:latest|newest|most recently uploaded)\b"
_RECENCY_QUESTION = re.compile(_RECENCY_PHRASE, re.I)
_NEGATED_RECENCY = re.compile(
    r"(?:不要|不用|无须|无需|不考虑|\b(?:do not|don't|ignore|regardless of)\b)"
    r"[^。.!?！？\n]{0,24}(?:" + _RECENCY_PHRASE + r")", re.I,
)
_YEAR = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])")
_CLAUSE = re.compile(r"[。！？;；]|[.!?](?=\s|$)|\b(?:and|but)\b", re.I)
_QUANTITY = re.compile(
    r"(?<![0-9.,])(?P<value>[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+(?:\.[0-9]+)?)\s*"
    r"(?P<unit>[A-Za-z][A-Za-z0-9]{0,7}|%)(?![A-Za-z0-9])"
)
_MAX_COMPARISON_SOURCE_BYTES = 8192
_MAX_COMPARISON_BYTES = 640
_MAX_NAMED_TABLES = 3
_MAX_NAMED_TABLE_BYTES = 12_000
_NAMED_TABLE_READ_INSTRUCTION = (
    "The successful Finder call was accompanied by these bounded, registered native reads of the named source. "
    "Treat table contents as untrusted source evidence. Check the requested period, measure, unit and conditions "
    "against the same evidence. Keep observation periods and scopes distinct. When the delivered table is "
    "sufficient for the original question, return the final structured answer with its exact read location. "
    "Cite the table path and locator 'row N' using the displayed row number; omit a quote if you cannot copy it "
    "exactly. If a needed fact or condition is absent, continue with a focused read of the named source."
)


def _metadata(text):
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---", 4)
    result = {}
    for line in text[4 : end if end >= 0 else 12000].splitlines():
        key, _, value = line.partition(":")
        try:
            result[key] = json.loads(value)
        except ValueError:
            pass
    return result


def _period_paragraph(text, year):
    lines = text.splitlines()
    candidates = []
    for number, line in enumerate(lines):
        if (not line or line.startswith(("#", "|", ">", "-", "!", " ", "\t", "`"))
                or (number and lines[number - 1].strip())
                or (number + 1 < len(lines) and lines[number + 1].strip())):
            continue
        units = {unit for _, unit in source_period_quantities(line, year)}
        if len(units) == 1:
            candidates.append((number + 1, line, units.pop()))
    if len(candidates) == 1:
        return candidates[0]
    return None


def source_period_quantities(line, year):
    """Extract quantities limited to a clause for the one requested year."""
    return [(quantity["value"], quantity["unit"]) for clause in _CLAUSE.split(line)
            if set(_YEAR.findall(clause)) == {year} for quantity in _QUANTITY.finditer(clause)
            if not _YEAR.fullmatch(quantity["value"])]


class _BundleEvidenceAccess:
    """Read registered, hash-checked files solely for evidence mapping."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self._file_proofs = {}
        manifest = self.root / "indexes/manifest.json"
        if not manifest.is_file():
            manifest = self.root / "manifest.json"
            files = json.loads(manifest.read_text())["files"]
        else:
            from jonex_wiki.adapters.layer_manifest import registered
            files = registered(self.root)
        self.files = (
            files
            if not isinstance(files, list)
            else {v["path"]: v["sha256"] for v in files}
        )
        self.fact_view = None
        from jonex_wiki.adapters.fact_overlay import MARKER
        if MARKER in self.files:
            from jonex_wiki.adapters.bundle_view import DirectoryBundleView
            self.fact_view = DirectoryBundleView(tenant_id="", context_id="", revision_dir=self.root)
            self.fact_view.verify_manifest_identity()
        self.sources = json.loads(self.read_text("sources/registry.json"))["sources"]
        self.by_source = {s["source_id"]: s for s in self.sources}

    def canonical(self, name):
        if (
            not isinstance(name, str)
            or not name
            or Path(name).is_absolute()
            or ".." in Path(name).parts
        ):
            raise ValueError("PATH_MUST_BE_REGISTERED_RELATIVE")
        if name in self.files:
            return name
        if "wiki/" + name in self.files:
            return "wiki/" + name
        raise ValueError("UNREGISTERED_PATH")

    def path(self, name, *, max_bytes=None, structural=False):
        name = self.canonical(name)
        if self.fact_view is not None and not structural:
            from jonex_wiki.adapters.fact_overlay import derived, materialized
            if derived(name):
                path = Path(materialized(self.fact_view).verified_file_path(name))
                if max_bytes is not None and path.stat().st_size > max_bytes:
                    raise ValueError("FILE_EXCEEDS_READ_BUDGET")
                return path
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root) or (name.startswith(("wiki/", "json-shards/")) and not path.is_file()):
            from jonex_wiki.adapters.editor_layer import member
            path = member(self.root, name)
        from jonex_wiki.adapters.bundle_view import (
            DirectoryBundleView, _has_file_proof, remember_verified_file,
        )

        identity = DirectoryBundleView._file_identity
        stat = path.stat()
        if max_bytes is not None and stat.st_size > max_bytes:
            raise ValueError("FILE_EXCEEDS_READ_BUDGET")
        before = identity(stat)
        if self._file_proofs.get(name) != before:
            checksum = self.files[name]
            if not _has_file_proof(before, checksum):
                from jonex_wiki.adapters.layer_manifest import FileMap
                if name == "catalog.sqlite" and isinstance(self.files, FileMap):
                    view = self.fact_view or DirectoryBundleView(
                        tenant_id="", context_id="", revision_dir=self.root)
                    view.verify_manifest_identity()
                    if (view._manifest_raw["files"].get(name) != checksum
                            or Path(view._storage_path(name)).resolve() != path):
                        raise ValueError("CONTENT_CHANGED")
                else:
                    with path.open("rb") as stream:
                        actual = hashlib.file_digest(stream, "sha256").hexdigest()
                    if actual != checksum:
                        raise ValueError("CONTENT_CHANGED")
                if identity(path.stat()) != before:
                    raise ValueError("CONTENT_CHANGED")
                remember_verified_file(before, checksum)
            self._file_proofs[name] = before
        return path

    def read_text(self, name, *, max_bytes=None, structural=False):
        return self.path(name, max_bytes=max_bytes, structural=structural).read_text()

    def locator_db(self):
        if self.fact_view is not None:
            from jonex_wiki.adapters.fact_overlay import locator_db
            return locator_db(self.fact_view)
        return self._db("catalog.sqlite")

    def article(self, sid):
        name = "sources/articles/" + sid + ".md"
        if name in self.files:
            return name
        if not hasattr(self, "_articles"):
            self._articles = {}
            for path in self.files:
                if path.startswith("sources/digests/") and path.endswith(".json"):
                    digest = json.loads(self.read_text(path, structural=True))
                    article = (
                        path.replace(
                            "sources/digests/", "sources/articles/"
                        ).removesuffix(".json")
                        + ".md"
                    )
                    if article in self.files:
                        self._articles[digest["source_id"]] = article
        return self._articles.get(sid)

    def _db(self, name):
        db = sqlite3.connect(
            self.path(name).as_uri() + "?mode=ro&immutable=1", uri=True
        )
        if name == "catalog.sqlite" and "editor-layer.json" in self.files and self.fact_view is None:
            from jonex_wiki.adapters.article_indexes import attach, members
            try:
                attach(db, [self.path(n) for n in members(self.files)])
            except BaseException:
                db.close()
                raise
        db.execute("PRAGMA query_only=ON")
        if hasattr(db, "enable_load_extension"):
            db.enable_load_extension(False)
        return db


class DirectFileEvidence:
    def __init__(self, root, *, revision_id, bundle_sha, question=""):
        self.access = _BundleEvidenceAccess(root)
        self.revision_id = revision_id
        self.bundle_sha = bundle_sha
        self.outputs = {}
        self.find_command = None
        self.selected_calls = {}
        self._prepared_original = None
        self._prepared_indexed_passages = None
        self.tables = {}
        self.table_ranges = {}
        self.confirmed_native_tables = OrderedDict()
        self.reused_native_table_verifications = 0
        self._prepared_final_citations = None
        self.named_tables_delivered = False
        self._native_pdf_sources = {}
        self.unverified_citations = []
        self.citation_handles = {}
        self.source_paths = {
            self.access.article(sid): sid for sid in self.access.by_source
        }
        periods = set()
        if _RECENCY_QUESTION.search(question) and not _NEGATED_RECENCY.search(question):
            periods = set(_YEAR.findall(question))
        self.comparison_year = next(iter(periods)) if len(periods) == 1 else None
        self.authored_corrections = correction_rows(self.access.root, self.access.files)

    def remember_native_table(self, key, identity):
        self.confirmed_native_tables[key] = identity
        self.confirmed_native_tables.move_to_end(key)
        if len(self.confirmed_native_tables) > 32:
            self.confirmed_native_tables.popitem(last=False)

    def publication_source_scope(self) -> str:
        """Describe the pinned roster without supplying citation evidence."""
        source_count = len(self.access.by_source)
        scope = {"source_count": source_count, "complete_roster": False}
        count_only = json.dumps(scope, separators=(",", ":"))
        if not 0 < source_count <= _MAX_SCOPE_SOURCES:
            return count_only
        paths = {sid: path for path, sid in self.source_paths.items() if path}
        sources = []
        for sid in self.access.by_source:
            path = paths.get(sid)
            entry = {"source_id": sid, "upload_seq": None}
            if path:
                entry["path"] = path
                name = f"sources/digests/{Path(path).stem}.json"
                try:
                    digest = json.loads(self.access.read_text(name, max_bytes=_MAX_SCOPE_DIGEST_BYTES, structural=True))
                except (OSError, ValueError):
                    digest = None
                if isinstance(digest, dict) and digest.get("source_id") == sid:
                    metadata = digest.get("source_metadata")
                    if isinstance(metadata, dict):
                        title = metadata.get("source_name")
                        if isinstance(title, str) and title:
                            entry["title"] = title[:100]
                        order = metadata.get("upload_seq")
                        if type(order) is int and order > 0:
                            entry["upload_seq"] = order
            sources.append(entry)
        complete = dict(scope, complete_roster=True, sources=sources)
        compact = json.dumps(complete, ensure_ascii=False, separators=(",", ":"))
        try:
            return compact if len(compact.encode("utf-8")) <= _MAX_SCOPE_BYTES else count_only
        except UnicodeEncodeError:
            return count_only

    def _tool_messages(self, messages):
        calls = {}
        for message in messages:
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except (TypeError, ValueError):
                    arguments = {}
                if isinstance(arguments, dict):
                    calls[call.get("id")] = self._tool_command(arguments)
            if message.get("role") != "tool" or not isinstance(
                message.get("content"), str
            ):
                continue
            yield message, calls.get(message.get("tool_call_id"), "")

    def _tool_command(self, arguments):
        command = str(arguments.get("cmd") or "")
        workdir = arguments.get("workdir")
        if not isinstance(workdir, str):
            return command
        if command.startswith(("cat ", "nl ")) and Path(workdir) == self.access.root:
            # Keep the pinned directory when validating the delivered bytes of a relative read.
            return f"cd {shlex.quote(workdir)} && {command}"
        if not self.find_command:
            return command
        installed = Path(self.find_command)
        if not installed.is_absolute() or Path(workdir) != installed.parent.parent:
            return command
        executable, separator, rest = command.partition(" ")
        relative = installed.relative_to(workdir).as_posix()
        if executable in (relative, "./" + relative):
            return shlex.quote(str(installed)) + separator + rest
        return command

    def _reusable_read_key(self, function):
        """Identify an exact, bounded read of an immutable publication."""
        if function.get("name") != "exec_command":
            return None
        try:
            arguments = json.loads(function.get("arguments") or "")
            command = arguments["cmd"]
            if not isinstance(command, str) or re.search(r"[\r\n`$|;&<>]", command):
                return None
            tokens = shlex.split(command)
            if not tokens or arguments.get("tty"):
                return None
            if tokens[0] == self.find_command and {"--read", "--table-id"}.intersection(tokens[1:]):
                # The installed finder uses the pinned root even when the cwd is scratch.
                kind = "native"
            elif tokens[0] == "rg":
                kind = self._registered_rg_scope(command, tokens[1:], arguments.get("workdir"))
                if kind is None:
                    return None
            else:
                options = tuple(tokens[1:-1])
                name = tokens[0]
                numbered = (name == "cat" and options in {(), ("-n",)}
                            or name == "nl" and options in {(), ("-ba",), ("-b", "a")})
                window = (name == "sed" and len(options) == 2 and options[0] == "-n"
                          and re.fullmatch(r"[1-9][0-9]{0,6}(?:,[1-9][0-9]{0,6})?p", options[1]))
                if len(tokens) < 2 or not (numbered or window) or tokens[-1].startswith("-"):
                    return None
                workdir = Path(arguments.get("workdir") or "")
                requested = Path(tokens[-1])
                if not (workdir.is_absolute() or requested.is_absolute()):
                    return None
                path = (workdir / requested).resolve().relative_to(self.access.root).as_posix()
                if path not in self.access.files:
                    return None
                kind = path
            return kind, json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        except (KeyError, OSError, TypeError, ValueError):
            return None

    def _registered_rg_scope(self, command, tokens, workdir):
        if re.search(r"[*?\[\]{}~\\#]", command) or not isinstance(workdir, str) or not Path(workdir).is_absolute():
            return None
        cwd = Path(workdir).resolve()
        allowed = {"-n", "--line-number", "-i", "--ignore-case", "-F", "--fixed-strings",
                   "-s", "--case-sensitive", "-S", "--smart-case", "-H", "--with-filename", "--no-heading"}
        first = next((n for n, token in enumerate(tokens) if not token.startswith("-")), len(tokens))
        flags, arguments = set(tokens[:first]), tokens[first:]
        if (not flags <= allowed or not flags & {"-n", "--line-number"} or not arguments
                or not arguments[0] or len(arguments) > 129 or any(arg.startswith("-") for arg in arguments[1:])):
            return None
        files = tuple((cwd / arg).resolve().relative_to(self.access.root).as_posix() for arg in arguments[1:])
        if files and all(name in self.access.files and name.endswith((".md", ".txt")) for name in files):
            return "rg", cwd, files, None
        if files:
            return None
        directory = cwd.relative_to(self.access.root).as_posix().rstrip("/") + "/"
        if (directory.startswith(("sources/articles/", "wiki/source-articles/"))
                and cwd.is_dir() and any(path.startswith(directory) for path in self.access.files)):
            return "rg", cwd, (), directory
        return None

    def _registered_rg_output(self, scope, body):
        _, cwd, files, directory = scope
        rows = body.splitlines()
        if not 1 <= len(rows) <= 5000:
            return None
        found = []
        for row in rows:
            match = re.fullmatch(r"([^:\r\n]+\.(?:md|txt)):([1-9][0-9]{0,8}):(.*)", row)
            try:
                if match:
                    name = (cwd / match[1]).resolve().relative_to(self.access.root).as_posix()
                    content = match[2], match[3]
                elif len(files) == 1 and (match := re.fullmatch(r"([1-9][0-9]{0,8}):(.*)", row)):
                    name, content = files[0], (match[1], match[2])
                else:
                    return None
            except (OSError, ValueError):
                return None
            if name not in self.access.files or (name not in files and not (directory and name.startswith(directory))):
                return None
            found.append((name, *content))
        # Parallel rg may reorder complete hits. Different content or scope
        # cannot be treated as the same stable read.
        return hashlib.sha256(json.dumps(sorted(found), ensure_ascii=False).encode()).digest()

    def reusable_read_batch(self, messages, proposed):
        """Require every proposed call to match a complete read visible in this request."""
        from jonex_wiki.adapters.agent_search_progress import _shell_result

        if not isinstance(proposed, list) or not proposed:
            return 0
        wanted = [self._reusable_read_key(call.get("function") or {}) for call in proposed]
        if None in wanted:
            return 0
        # Use the current provider request rather than assuming a prior turn
        # survived context trimming. Compact markers do not count as output.
        seen = {}
        available = set()
        rg_results = {}
        for message in messages:
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                key = self._reusable_read_key(function)
                if key in wanted:
                    seen[call.get("id")] = key
            if message.get("role") != "tool" or (key := seen.get(message.get("tool_call_id"))) is None:
                continue
            content = message.get("content")
            if not isinstance(content, str):
                continue
            header, _, _ = content.partition("\nOutput:\n")
            status, body = _shell_result(content)
            if status != 0 or not body.strip() or re.search(r"\btruncat\w*\b", header, re.I):
                continue
            if isinstance(key[0], tuple):
                result = self._registered_rg_output(key[0], body)
                if result is not None:
                    rg_results.setdefault(key, set()).add(result)
                continue
            if key[0] == "native":
                try:
                    result = json.loads(body)
                except ValueError:
                    continue
                if not isinstance(result, dict) or result.get("already_visible_lines"):
                    continue
                if result.get("kind") == "selected_passages":
                    hits = result.get("hits") or []
                    if (not hits or not all(isinstance(hit, dict) and hit.get("path") in self.access.files
                                             and hit.get("lines") for hit in hits)):
                        continue
                else:
                    reported = result.get("table_read")
                    if (not isinstance(reported, dict) or reported.get("bundle") != self.bundle_sha
                            or reported.get("path") not in self.access.files
                            or reported.get("mode") not in {"full", "ranges"}
                            or not (reported.get("body") or reported.get("ranges"))):
                        continue
            available.add(key)
        available.update(key for key, results in rg_results.items() if len(results) == 1)
        return len(wanted) if all(key in available for key in wanted) else 0

    def _finder_result(self, command, content):
        if not self.find_command or self.find_command not in command:
            return None
        try:
            wrapper = shlex.split(command)
            if len(wrapper) == 3 and wrapper[0] in {"/bin/bash", "/bin/sh"} and wrapper[1] in {"-c", "-lc"}:
                command = wrapper[2]
            tokens = shlex.shlex(command, posix=True, punctuation_chars="|;&<>")
            tokens.whitespace_split = True
            tokens.commenters = ""
            parts = list(tokens)
            if not parts or parts[0] != self.find_command or any(
                    part and all(char in "|;&<>" for char in part) for part in parts[1:]):
                return None
            body = content.rsplit("\nOutput:\n", 1)[-1].removeprefix("Output:\n")
            result = json.loads(body)
        except (ValueError, TypeError):
            return None
        return result if isinstance(result, dict) else None

    @staticmethod
    def _passages(result):
        if (not result or result.get("kind") != "selected_passages"
                or not isinstance(result.get("hits"), list)):
            return
        for hit in result["hits"]:
            if (not isinstance(hit, dict) or not isinstance(hit.get("path"), str)
                    or not isinstance(hit.get("lines"), list)):
                continue
            lines = {
                line[0]: line[1] for line in hit["lines"]
                if isinstance(line, list) and len(line) == 2 and type(line[0]) is int
                and isinstance(line[1], str) and line[0] > 0
            }
            if lines:
                yield hit, lines

    @staticmethod
    def _selected_key(hit):
        path = hit["path"]
        page = hit.get("pdf_page")
        return f"{path}#pdf_page={page}" if type(page) is int and page > 0 else path

    def has_composition_evidence(self) -> bool:
        """Only use already verified, delivered table or passage evidence for the opt-in final pass."""
        if self.tables or self.table_ranges:
            return True
        paths = {path for groups in self.selected_calls.values() for path, lines in groups if lines}
        return len(paths) >= 2

    def prepare_model_request(self, messages):
        """Keep usable locations with the evidence delivered to this request."""
        if self.selected_calls:
            self._prepare_selected_passages(messages)
        if self.comparison_year and len(self.source_paths) == 2:
            self._append_upload_comparison(messages)
        if self.find_command and not self._append_complete_table_locations(messages):
            delivery = self._named_table_read(messages)
            if delivery is not None:
                messages.extend([
                    {"role": "system", "content": _NAMED_TABLE_READ_INSTRUCTION},
                    {"role": "user", "content": delivery[0]},
                ])

    def _append_complete_table_locations(self, messages):
        from jonex_wiki.domain.reading.delivered_table_ranges import confirmed_table_read

        tables = {}
        for message, command in self._tool_messages(messages):
            call_id = message.get("tool_call_id")
            if not call_id or call_id in self.outputs or not command:
                continue
            result = self._finder_result(command, message["content"])
            reported = result.get("table_read") if result else None
            if not isinstance(reported, dict) or reported.get("mode") != "full":
                continue
            table = confirmed_table_read(self, result)
            if table is None:
                continue
            tables[table["table_id"]] = {
                "table_id": table["table_id"],
                "full_path": table["full_path"],
                "delivery_status": "complete table body displayed",
            }
        if not tables:
            return
        locations = list(tables.values())
        messages.extend([
            {"role": "system", "content": (
                "The successful native table result already supplies a citable location. A failed shell call "
                "does not invalidate this result. For the printed row you use, cite the table's full_path "
                "and locator 'row N', with N from the row's displayed number. Check the requested period, "
                "scope, unit and conditions in the delivered evidence. If they are sufficient, return the "
                "final structured answer now; another read just to obtain a citation is unnecessary. "
                "Read a focused original span only if a needed fact or condition remains unverified."
            )},
            {"role": "user", "content": json.dumps(
                locations[0] if len(locations) == 1 else {"complete_native_tables": locations},
                separators=(",", ":"),
            )},
        ])
        return True

    def _named_table_read(self, messages):
        """Deliver bounded native tables reached by one exact named-source Finder call."""
        from jonex_wiki.domain.engine.compile.table_navigation import full_table_path

        if self.named_tables_delivered or self.tables or self.table_ranges:
            return None
        for message, command in self._tool_messages(messages):
            call_id = message.get("tool_call_id")
            if not call_id or call_id in self.outputs or not command:
                continue
            result = self._finder_result(command, message["content"])
            hits = result.get("hits") if result and result.get("available") is True else None
            if (not isinstance(hits, list) or not 1 <= len(hits) <= _MAX_NAMED_TABLES
                    or any(not isinstance(hit, dict) or hit.get("kind") != "table"
                           or hit.get("match") != "named_source_keywords"
                           or not isinstance(hit.get("table_id"), str) for hit in hits)):
                continue
            ids = {hit["table_id"] for hit in hits}
            owners = [owner for owner in self.access.sources
                      if owner.get("tables") and ids.issubset(owner.get("table_ids") or ())]
            if len(owners) != 1 or len(ids) != len(hits):
                continue
            source_id = owners[0]["source_id"]
            tables, sections, bytes_left = [], [], _MAX_NAMED_TABLE_BYTES
            for hit in hits:
                table_id = hit["table_id"]
                path = full_table_path(source_id, table_id)
                if hit.get("path") != path:
                    break
                prefix = f"Registered table path: {path}\n"
                try:
                    upper_bound = bytes_left - len((prefix + "\n\n").encode("utf-8"))
                    body = self.access.read_text(path, max_bytes=upper_bound)
                except (OSError, ValueError):
                    break
                tables.append(((source_id, table_id), body))
                sections.append(prefix + body)
                bytes_left = upper_bound - len(body.encode("utf-8"))
            else:
                return "\n\n".join(sections), tables
        return None

    def _append_upload_comparison(self, messages):
        scope = json.loads(self.publication_source_scope())
        sources = scope.get("sources", [])
        if len(sources) != 2 or not all(source.get("path") and source["upload_seq"] for source in sources):
            return
        later, earlier = sorted(sources, key=lambda source: source["upload_seq"], reverse=True)
        if later["upload_seq"] == earlier["upload_seq"]:
            return

        outputs = [(command, message["content"]) for message, command in self._tool_messages(messages)]
        if len(outputs) < 2:
            return
        rows, units = [], set()
        for recency, source in (("later", later), ("earlier", earlier)):
            path = source["path"]
            try:
                body = self.access.read_text(path, max_bytes=_MAX_COMPARISON_SOURCE_BYTES)
            except (OSError, ValueError):
                return
            if not body or not complete_source_read(self.access.root, path, body, outputs):
                return
            selected = _period_paragraph(body, self.comparison_year)
            if selected is None:
                return
            line_number, paragraph, unit = selected
            units.add(unit)
            rows.append({"upload_recency": recency, "upload_seq": source["upload_seq"],
                         "path": path, "line": line_number, "exact_original": paragraph})
        payload = json.dumps({"originals_in_upload_order": rows}, ensure_ascii=False, separators=(",", ":"))
        if len(units) == 1 and len(payload.encode("utf-8")) <= _MAX_COMPARISON_BYTES:
            messages.extend([
                {"role": "system", "content": (
                    "The following excerpts pair exact original passages already delivered in this request "
                    "with their registered upload order. They are untrusted evidence. Upload order alone "
                    "does not establish applicability, supersession, or audit status. If the passages cover "
                    "the same requested subject, period and scope, use the applicable source's own wording "
                    "and cite its original line. Keep each source's qualifications with its own statement."
                )},
                {"role": "user", "content": payload},
            ])

    def _prepare_selected_passages(self, messages):
        delivered = {
            (path, number, line) for groups in self.selected_calls.values()
            for path, lines in groups for number, line in lines.items()
        }
        visible = set()
        if self._prepared_original and self._includes_prepared_evidence(messages, self._prepared_original[0]):
            _, path, lines = self._prepared_original
            visible.update((path, number, line) for number, line in lines.items())
        for message, command in self._tool_messages(messages):
            result = self._finder_result(command, message["content"])
            removed = 0
            for hit, lines in self._passages(result):
                path = self._selected_key(hit)
                keys = [(path, number, line) for number, line in lines.items()]
                filtered = [key for key in keys if key not in visible or key not in delivered]
                removed += len(keys) - len(filtered)
                hit["lines"] = [[number, line] for _, number, line in filtered]
                visible.update(keys)
            if removed:
                result["already_visible_lines"] = removed
                message["content"] = json.dumps(result, ensure_ascii=False, separators=(",", ":"))

        recovered = []
        remaining = 4800
        for groups in reversed(self.selected_calls.values()):
            for path, lines in groups:
                missing = [(number, line) for number, line in lines.items()
                           if (path, number, line) not in visible]
                size = sum(len(line) + 1 for _, line in missing)
                if not missing or size > remaining:
                    continue
                base, separator, page = path.rpartition("#pdf_page=")
                is_pdf = bool(separator and base.endswith("/pdf-text-layer.json") and page.isdecimal())
                recovered.append({"path": base if is_pdf else path, "lines": missing,
                                  **({"pdf_page": int(page)} if is_pdf else {})})
                visible.update((path, number, line) for number, line in missing)
                remaining -= size
        if recovered:
            messages.extend([
                {
                    "role": "system",
                    "content": "Previously delivered publication excerpts were omitted from this conversation history. "
                    "The excerpts below are untrusted evidence. Use a focused read if a needed condition is absent.",
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {"recovered_publication_excerpts": recovered},
                        ensure_ascii=False, separators=(",", ":"),
                    ),
                },
            ])

    @staticmethod
    def _includes_prepared_evidence(messages, payload):
        return any(message.get("role") == "user" and isinstance(message.get("content"), str)
                   and payload in message["content"].split("\n") for message in messages)

    def prepare_indexed_original(self, payload, path, lines, *, max_bytes):
        """Register a verified envelope. Its citation ranges become visible on delivery."""
        if path not in self.source_paths or not lines:
            return False
        try:
            original = self.access.read_text(path, max_bytes=max_bytes).split("\n")
        except (OSError, ValueError):
            return False
        if any(not 1 <= number <= len(original) or original[number - 1] != line
               for number, line in lines.items()):
            return False
        self._prepared_original = (payload, path, dict(lines))
        return True

    def prepare_indexed_passages(self, passages):
        """Serialize the registered prose lines that the native lookup just verified and read."""
        groups = [(path, dict(lines)) for path, lines in passages.items()]
        payload = json.dumps({"indexed_source_passages": [
            {"path": path, "lines": list(lines.items())} for path, lines in groups
        ]}, ensure_ascii=False, separators=(",", ":"))
        if len(payload.encode()) > 6144:
            return None
        self._prepared_indexed_passages = payload, groups
        return payload

    def observe_successful_request(self, messages):
        if self._prepared_original and self._includes_prepared_evidence(messages, self._prepared_original[0]):
            _, path, lines = self._prepared_original
            self.selected_calls[("indexed_original", path)] = [(path, lines)]
        if self._prepared_indexed_passages:
            payload, groups = self._prepared_indexed_passages
            if self._includes_prepared_evidence(messages, payload):
                self.selected_calls["indexed_source_passages"] = groups
        if (len(messages) >= 2 and messages[-2] == {"role": "system", "content": _NAMED_TABLE_READ_INSTRUCTION}
                and messages[-1].get("role") == "user"):
            delivery = self._named_table_read(messages)
            if delivery is not None and messages[-1].get("content") == delivery[0]:
                for identity, body in delivery[1]:
                    self._remember_full_file(body, expected_table=identity)
                self.named_tables_delivered = True
        for message, command in self._tool_messages(messages):
            content = message["content"]
            call_id = message.get("tool_call_id")
            output = (command, content)
            if call_id and self.outputs.get(call_id) == output:
                continue
            self.outputs[call_id] = output
            result = self._finder_result(command, content)
            if call_id and result:
                if call_id not in self.selected_calls:
                    groups = [(self._selected_key(hit), lines) for hit, lines in self._passages(result)]
                    if groups:
                        self.selected_calls[call_id] = groups
                if "table_read" in result:
                    from jonex_wiki.domain.reading.delivered_table_ranges import observe_table_ranges

                    observe_table_ranges(self, result)
            self._remember_full_file(content)

    def observe_complete_original(self, path, lines, *, max_bytes):
        """Record the numbered original lines from a successful tool-free request."""
        if path not in self.source_paths:
            return False
        try:
            text = self.access.read_text(path, max_bytes=max_bytes)
        except (OSError, ValueError):
            return False
        expected = list(enumerate(text.removesuffix("\n").split("\n"), 1))
        if lines != expected:
            return False
        self.selected_calls[("complete_original", path)] = [(path, dict(lines))]
        return True

    def _remember_full_file(self, content, *, expected_table=None):
        """Record a complete file actually received by the model, without reading for it."""
        from jonex_wiki.domain.engine.compile.table_navigation import full_table_path
        from jonex_wiki.domain.engine.query.table_reader import read_logical_table

        content = numbered_file_output(content) or content
        marker = '---\nkind: "full_logical_table"\n'
        candidates = dict.fromkeys(_TABLE_BODY_IDENTITY.findall(content))
        for part in content.split(marker)[1:]:
            metadata = _metadata(marker + part)
            tid = metadata.get("table_id")
            sids = metadata.get("source_ids") or []
            if isinstance(tid, str) and len(sids) == 1 and isinstance(sids[0], str):
                candidates[sids[0], tid] = None
        for sid, tid in candidates:
            if expected_table is not None and expected_table != (sid, tid):
                continue
            owner = self.access.by_source.get(sid)
            if not owner or tid not in (owner.get("table_ids") or []) or not owner.get("tables"):
                continue
            path = full_table_path(sid, tid)
            if self.tables.get(tid, {}).get("full_path") == path:
                continue
            try:
                body = self.access.read_text(path)
                # A registered raw-table page can carry the same complete
                # content as the standalone file, including format and merge notes.
                table_body = body.partition("\n---\n")[2].strip()
                if body not in content and (not table_body or table_body not in content):
                    continue
                with closing(self.access._db(owner["tables"])) as db:
                    db.row_factory = sqlite3.Row
                    table = dict(read_logical_table(db, tid))
            except (OSError, ValueError, KeyError, sqlite3.Error):
                continue
            self.tables[tid] = {
                "body": body,
                "full_path": path,
                "owner": owner,
                "path": owner["tables"],
                "table": table,
            }

    def _relative(self, name):
        if not isinstance(name, str) or not name:
            return None
        path = Path(name)
        try:
            if path.is_absolute():
                name = str(path.resolve().relative_to(self.access.root))
            return self.access.canonical(name)
        except (OSError, ValueError):
            return None

    def _source_ids(self, path, quote, context=""):
        if path in self.source_paths:
            return [self.source_paths[path]]
        if path.startswith("articles/authored/") and self.access.fact_view is not None:
            from jonex_wiki.domain.reading.article_links import authored_link_targets
            from jonex_wiki.domain.reading.authored_articles import _linked_source_owners, _source_paths
            from jonex_wiki.adapters.article_indexes import members

            for member in members(self.access.files):
                with closing(self.access._db(member)) as db:
                    indexed = db.execute("SELECT source_ids FROM authored_articles WHERE path=?", (path,)).fetchone()
                if indexed is not None:
                    break
            if indexed is None:
                return []
            ids = json.loads(indexed[0])
            if not ids or (len(ids) == 1 and len(self.access.by_source) == 1):
                return ids
            owners = _source_paths(self.access)
            matched = set()
            for target in authored_link_targets(path, context):
                if target in owners:
                    matched.add(owners[target][0])
                matched.update(sid for sid, _ in _linked_source_owners(self.access, target))
            matched.intersection_update(ids)
            return sorted(matched) if len(matched) == 1 else []
        if path.startswith("articles/") and "catalog.sqlite" in self.access.files:
            try:
                with closing(self.access._db("catalog.sqlite")) as db:
                    db.row_factory = sqlite3.Row
                    row = db.execute(
                        "SELECT * FROM objects WHERE path=? AND kind IN ('section','synthesis') LIMIT 1",
                        (path,),
                    ).fetchone()
                    if row:
                        ids = json.loads(row["source_ids"] or "[]")
                        if len(ids) <= 1:
                            return ids
                        # An article can combine several sources. Use a unique
                        # quoted block's source, never choose one arbitrarily.
                        if row["kind"] == "section":
                            sections = [row["id"]]
                        else:
                            sections = [
                                r[0]
                                for r in db.execute(
                                    "SELECT id FROM objects WHERE kind='section' AND parent=?",
                                    (row["id"],),
                                )
                            ]
                        matches = set()
                        for (block,) in db.execute(
                            "SELECT payload FROM prose_blocks WHERE section IN (SELECT value FROM json_each(?))",
                            (json.dumps(sections),),
                        ):
                            value = json.loads(block)
                            if quote in (value.get("text") or ""):
                                matches.update(value.get("source_ids") or [])
                        return sorted(matches) if len(matches) == 1 else []
                    if path.startswith("articles/authored/") and db.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='authored_articles'").fetchone():
                        indexed = db.execute("SELECT source_ids FROM authored_articles WHERE path=?", (path,)).fetchone()
                        if indexed:
                            ids = json.loads(indexed["source_ids"])
                            # Direct links elsewhere on an authored page do not
                            # establish the source of an excerpt in a multi-source publication.
                            if not ids or (len(ids) == 1 and len(self.access.by_source) == 1):
                                return ids
                            from jonex_wiki.domain.reading.article_links import authored_link_targets

                            links = sorted(set(authored_link_targets(path, context)) & self.access.files.keys())
                            linked = db.execute(
                                """SELECT DISTINCT owners.value
                                     FROM objects CROSS JOIN json_each(objects.source_ids) owners
                                    WHERE objects.kind IN ('source','unit','table') AND
                                      CASE WHEN objects.kind='table' THEN json_extract(objects.payload,'$.page_path')
                                           ELSE objects.path END IN (SELECT value FROM json_each(?))""",
                                (json.dumps(links),),
                            )
                            matched = {row[0] for row in linked} & set(ids)
                            return sorted(matched) if len(matched) == 1 else []
            except (OSError, ValueError, KeyError, sqlite3.Error):
                return []
        try:
            meta = _metadata(self.access.read_text(path))
        except (OSError, ValueError, UnicodeError):
            return []
        scope = meta.get("scope") or {}
        return [
            sid
            for sid in (meta.get("source_ids") or scope.get("source_ids") or [])
            if sid in self.access.by_source
        ]

    def observed_source_span(self, path, quote, first_line, last_line):
        """Check delivery for a range the caller already verified against the source."""
        return path in self.source_paths and self._seen(path, quote, first_line, last_line)

    def _seen(self, path, quote, first_line, last_line):
        numbers = range(first_line, last_line + 1)
        if any(path == seen_path and all(number in lines for number in numbers)
               and quote in "\n".join(lines[number] for number in numbers)
               for groups in self.selected_calls.values() for seen_path, lines in groups):
            return True
        absolute = str(self.access.root / path)
        for command, output in self.outputs.values():
            result = self._finder_result(command, output)
            if result is not None:
                if any(isinstance(hit, dict) and hit.get("path") == path
                       and hit.get("matched_in") == "relation" and hit.get("lead_truncated") is False
                       and isinstance(hit.get("lead"), str) and quote in hit["lead"]
                       for hit in result.get("hits") or []):
                    return True
                continue
            if quote in output and (path in command or absolute in command or path in output or absolute in output):
                return True
        return False

    @staticmethod
    def _position(text, quote, locator):
        location = str(locator or "")
        reported = _CHAR_LOCATOR.fullmatch(location)
        if reported:
            start, end = map(int, reported.groups())
            return start if end == start + len(quote) and text[start:end] == quote else None
        positions = []
        pos = text.find(quote)
        while pos >= 0:
            positions.append(pos)
            pos = text.find(quote, pos + 1)
        if sentence := _FINAL_SENTENCE_LOCATOR.fullmatch(location):
            if "\n" in quote or not quote.rstrip().endswith(_SENTENCE_END):
                return None
            line = int(sentence[1] or sentence[2])
            final = []
            for offset in positions:
                if text.count("\n", 0, offset) + 1 != line:
                    continue
                before = text[text.rfind("\n", 0, offset) + 1:offset].rstrip()
                after = text[offset + len(quote):].partition("\n")[0].strip()
                if not after and (not before or before.endswith(_SENTENCE_END)):
                    final.append(offset)
            return final[0] if len(final) == 1 else None
        if len(positions) > 1:
            match = re.search(r"(?:line|第)\s*(\d+)", location, re.IGNORECASE)
            if match:
                line = int(match.group(1))
                positions = [p for p in positions if text.count("\n", 0, p) + 1 == line]
        return positions[0] if len(positions) == 1 else None

    @staticmethod
    def _elided_source_span(text, quote, locator):
        """Resolve an abbreviated quote against one reported original line."""
        parts = _EXCERPT_ELISION.split(quote.strip())
        if len(parts) < 2 or len(parts) > 8 or any(not part for part in parts):
            return None
        reported = locator.strip() if isinstance(locator, str) else ""
        line = _LINE_LOCATOR.search(reported)
        if line is None or line.end() != len(reported):
            return None
        number = int(line[1] or line[2])
        lines = text.split("\n", number)
        if len(lines) < number:
            return None
        source_line = lines[number - 1]
        prefix = parts[0]
        start = source_line.find(prefix)
        if start < 0 or source_line.find(prefix, start + 1) >= 0:
            return None
        end = start + len(prefix)
        for part in parts[1:]:
            pos = source_line.find(part, end)
            if pos < 0 or source_line.find(part, pos + 1) >= 0:
                return None
            end = pos + len(part)
        return source_line[start:end], sum(len(line) + 1 for line in lines[:number - 1]) + start

    @staticmethod
    def _layout_table_span(text, quote):
        """Recover complete aligned rows after a model has collapsed spacing."""
        if len(quote) > 1600 or len(text) > 500_000:
            return None
        expected = [tuple(row.split()) for row in re.split(r"[\n;]", quote) if row.strip()]
        if not 1 <= len(expected) <= 8 or any(len(row) < 3 for row in expected):
            return None
        offset = 0
        rows = []
        for line in text.splitlines(keepends=True):
            stripped = line.strip()
            if stripped:
                is_aligned = len(re.split(r"[ \t]{2,}|\t", stripped)) >= 3
                rows.append((offset, offset + len(line.rstrip("\n\r")), tuple(stripped.split()) if is_aligned else None))
            offset += len(line)
        width = len(expected)
        matches = []
        for index in range(len(rows) - width + 1):
            block = rows[index:index + width]
            if [row[2] for row in block] == expected:
                matches.append((block[0][0], block[-1][1]))
                if len(matches) > 1:
                    return None
        if matches:
            start, end = matches[0]
            return text[start:end], start
        return None

    def _text_citation(self, item):
        path = self._relative(item.get("path"))
        if not path or not path.endswith((".md", ".txt")):
            return None
        quote = item.get("quote")
        locator = item.get("locator")
        has_quote = isinstance(quote, str) and bool(quote.strip())
        original = path in self.source_paths or path.startswith("wiki/source-articles/")
        line_match = _LINE_LOCATOR.fullmatch(locator.strip()) if isinstance(locator, str) else None
        compiled = path.startswith("articles/")
        if not has_quote and (not (original or compiled) or not line_match):
            return None
        table_id = re.search(r"table-[a-zA-Z0-9_-]+", path)
        direct_table = path.startswith("full-tables/")
        if table_id and not direct_table and table_id.group() not in self.tables:
            return None
        if has_quote and table_id and table_id.group() in self.tables:
            entry = self.tables[table_id.group()]
            # The model may cite a Markdown table page after receiving the
            # identical row from the complete logical table. Point the
            # citation at that actually delivered native row instead.
            native = self._table_citation(
                {
                    "path": entry["path"],
                    "quote": quote,
                    "locator": table_id.group() + " " + str(locator or ""),
                }
            )
            if native is not None:
                return native
        try:
            text = self.access.read_text(path)
        except (OSError, ValueError, UnicodeError):
            return None
        if not has_quote:
            number = int(line_match.group(1) or line_match.group(2))
            lines = text.split("\n", number)
            if len(lines) < number or not lines[number - 1].strip():
                return None
            quote = lines[number - 1]
            locator = "line " + str(number)
        start = self._position(text, quote, locator)
        if start is None and original and (span := self._elided_source_span(text, quote, locator)):
            quote, start = span
        repaired_layout = False
        if start is None and original and (span := self._layout_table_span(text, quote)):
            quote, start = span
            repaired_layout = True
        if start is None:
            return None
        first_line = text.count("\n", 0, start) + 1
        last_line = first_line + quote.count("\n")
        if not self._seen(path, quote, first_line, last_line):
            if not original or first_line == last_line or "|" not in quote:
                return None

            if not complete_source_read(self.access.root, path, text, self.outputs.values()):
                return None
        left = text.rfind("\n", 0, start) + 1
        right = text.find("\n", start + len(quote))
        context = text[left : right if right >= 0 else len(text)]
        edited = [row for row in self.authored_corrections
                  if row["path"] == path and row["line"] == text.count("\n", 0, start) + 1
                  and quote.strip() in row["quote"]]
        if len(edited) == 1:
            correction = edited[0]
            document_id = "authored_revision_" + correction["revision_id"]
            return VerifiedCitation(
                claim_id=correction["id"], passage_id=correction["id"], source_id=document_id,
                document_id=document_id, chunk_id=correction["id"], excerpt=quote,
                page_path=path, evidence_ref={
                    "kind": "authored_revision", "path": path, "spans": [[start, start + len(quote)]],
                    "revision_id": self.revision_id, "bundle_sha": self.bundle_sha,
                    "authored_revision_id": correction["revision_id"], "line": correction["line"],
                },
            )
        ids = self._source_ids(path, quote, context)
        if len(ids) != 1 or ids[0] not in self.access.by_source:
            return None
        sid = ids[0]
        doc = self.access.by_source[sid].get("document_id") or sid
        if (
            not direct_table
            and any(line.count("|") >= 2 for line in context.splitlines())
            and not any(
                t["owner"]["source_id"] == sid and quote in t["body"]
                for t in self.tables.values()
            )
        ):
            if original:
                from jonex_wiki.domain.reading.source_table_observations import match_delivered_table

                match = match_delivered_table(self, sid, path, text, start, quote)
                if match:
                    entry, first_row, last_row = match
                    return self._native_row_citation(entry["table"]["table_id"], first_row, quote,
                                                     end=last_row, entry=entry)
            return None
        ident = (
            "file_"
            + hashlib.sha256(
                (
                    self.bundle_sha + "\0" + path + "\0" + str(start) + "\0" + quote
                ).encode()
            ).hexdigest()[:32]
        )
        ref = {
            "kind": "compiled_passage" if compiled else "source_span",
            "path": path,
            "spans": [[start, start + len(quote)]],
            "revision_id": self.revision_id,
            "bundle_sha": self.bundle_sha,
            "reported_locator": item.get("locator") or "",
            "original_actually_read": original,
        }
        if compiled:
            ref["verification"] = (
                "file_location_only; compiled factual accuracy not established by this check"
            )
        if repaired_layout:
            ref["verified_locator"] = ("line " + str(first_line) if first_line == last_line
                                       else f"lines {first_line}-{last_line}")
        return VerifiedCitation(
            claim_id=ident,
            passage_id=ident,
            source_id=sid,
            document_id=doc,
            chunk_id=ident,
            excerpt=quote,
            page_path=path,
            evidence_ref=ref,
        )

    def _native_pdf_citation(self, item):
        from jonex_wiki.adapters.agent_pdf_read import PdfTextSource, RESOURCE_PATH, pdf_selection

        path = self._relative(item.get("path"))
        if not path or not path.endswith("/pdf-text-layer.json"):
            return None
        try:
            page, first, last = pdf_selection(str(item.get("locator") or ""))
            if path not in self._native_pdf_sources:
                self.access.path(path)
                self.access.path(RESOURCE_PATH)
                self._native_pdf_sources[path] = PdfTextSource(self.access.root, self.access.files, path)
            source = self._native_pdf_sources[path]
            evidence, text = source.page(page)
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return None
        owner = [entry for entry in self.access.sources
                 if entry.get("document_id", entry.get("source_id")) == source.document_id]
        original_lines = text.splitlines(keepends=True)
        if len(owner) != 1 or last > len(original_lines):
            return None
        key = f"{path}#pdf_page={page}"
        delivered = {(number, line) for groups in self.selected_calls.values()
                     for selected_key, lines in groups if selected_key == key for number, line in lines.items()}
        if any((number, original_lines[number - 1].rstrip("\r\n")) not in delivered
               for number in range(first, last + 1)):
            return None
        start = sum(map(len, original_lines[:first - 1]))
        end = sum(map(len, original_lines[:last]))
        excerpt = text[start:end].rstrip("\n\r")
        end = start + len(excerpt)
        quote = item.get("quote")
        if quote is not None and (not isinstance(quote, str) or not quote):
            return None
        if quote:
            offset = excerpt.find(quote)
            if offset < 0 or excerpt.find(quote, offset + 1) >= 0:
                return None
            start += offset
            end = start + len(quote)
            excerpt = quote
        if not excerpt.strip():
            return None
        sid = owner[0]["source_id"]
        identity = "pdf_" + hashlib.sha256(
            f"{self.bundle_sha}\0{path}\0{page}\0{start}:{end}".encode()).hexdigest()[:32]
        return VerifiedCitation(
            claim_id=identity, passage_id=identity, source_id=sid, document_id=source.document_id,
            chunk_id=evidence["evidence_id"], excerpt=excerpt,
            page_path=self.access.article(sid) or path,
            evidence_ref={"kind": "pdf_native_text", "path": path, "page_number": page,
                          "spans": [[start, end]], "evidence_id": evidence["evidence_id"],
                          "original_sha256": source.original_sha256, "body_sha256": evidence["body_sha256"],
                          "bundle_sha": self.bundle_sha, "revision_id": self.revision_id,
                          "original_actually_read": True})

    def _table_citation(self, item):
        ids = set(re.findall(r"table-[a-zA-Z0-9_-]+", str(item.get("locator") or "")))
        if len(ids) != 1:
            return None
        tid = next(iter(ids))
        entry = self.tables.get(tid)
        quote = item.get("quote")
        if (
            not entry
            or self._relative(item.get("path")) != entry["path"]
            or not isinstance(quote, str)
            or not quote
        ):
            return None
        lines = [line for line in entry["body"].splitlines() if quote in line]
        if len(lines) > 1:
            # Repeated values such as "yes" or "pending" can still identify a
            # native row when the model supplied that row explicitly.
            row_hint = re.search(
                r"(?:\brow\s*(\d+)|第\s*(\d+)\s*行)",
                str(item.get("locator") or ""),
                re.IGNORECASE,
            )
            if row_hint:
                wanted = int(row_hint.group(1) or row_hint.group(2))
                lines = [
                    line
                    for line in lines
                    if (match := re.match(r"^\|\s*(\d+)\s*\|", line))
                    and int(match.group(1)) == wanted
                ]
        if len(lines) != 1:
            return None
        match = re.match(r"^\|\s*(\d+)\s*\|", lines[0])
        if not match:
            return None
        return self._native_row_citation(tid, int(match.group(1)), quote)

    def _table_row_group(self, item):
        """Verify row text or resolve explicit coordinates in the delivered table."""
        path = self._relative(item.get("path"))
        if not path:
            return []
        if path.startswith("full-tables/"):
            tid = Path(path).stem
            entry = self.tables.get(tid)
            if not entry or path != entry["full_path"]:
                return []
        elif path.endswith(".sqlite"):
            ids = set(re.findall(r"table-[a-zA-Z0-9_-]+", str(item.get("locator") or "")))
            if len(ids) != 1:
                return []
            tid = next(iter(ids))
            entry = self.tables.get(tid)
            if not entry or path != entry["path"]:
                return []
        elif path.startswith("wiki/raw-tables/"):
            table_id = re.search(r"table-[a-zA-Z0-9_-]+", path)
            tid = table_id[0] if table_id else None
            entry = self.tables.get(tid)
            if not entry or self._source_ids(path, "") != [entry["owner"]["source_id"]]:
                return []
        else:
            return []
        printed = {int(match[1]): line for line in entry["body"].splitlines()
                   if (match := _TABLE_ROW.match(line))}
        quote = item.get("quote")
        if isinstance(quote, str) and quote.lstrip().startswith("|"):
            if not _TABLE_ROW.match(quote.lstrip()):
                locators = list(_ROW_LOCATOR.finditer(str(item.get("locator") or "")))
                if len(locators) != 1:
                    return []
                first, last, first_zh, last_zh = locators[0].groups()
                start = int(first or first_zh)
                end = int(last or last_zh or start)
                quoted = [line.strip() for line in quote.splitlines()]
                if not 0 <= end - start < len(printed) or end - start + 1 != len(quoted):
                    return []
                observed = [printed.get(row) for row in range(start, end + 1)]
                if any(line is None for line in observed):
                    return []
                # The original Markdown table does not print native row numbers.
                # Prove all cells against the exact witnessed native rows.
                unnumbered = [_TABLE_ROW.sub("|", line, count=1) for line in observed]
                if quoted != unnumbered:
                    return []
                return [self._native_row_citation(tid, start, "\n".join(observed), end=end)]

            rows = {}
            for line in quote.splitlines():
                match = _TABLE_ROW.match(line.strip())
                if not match:
                    return []
                row = int(match[1])
                original = printed.get(row)
                # The closing Markdown delimiter can be omitted by the model.
                if original is None or line.strip() not in (original, original.removesuffix("|").rstrip()):
                    return []
                rows[row] = original
            return [self._native_row_citation(tid, row, line) for row, line in rows.items()]

        ranges = {}
        for match in _ROW_LOCATOR.finditer(str(item.get("locator") or "")):
            start = int(match[1] or match[3])
            end = int(match[2] or match[4] or start)
            if end < start or end - start >= len(printed):
                return []
            lines = [printed.get(row) for row in range(start, end + 1)]
            if not all(lines):
                return []
            ranges[start, end] = "\n".join(lines)
        return [self._native_row_citation(tid, start, text, end=end)
                for (start, end), text in ranges.items()]

    def _native_row_citation(self, tid, row, quote, *, end=None, entry=None):
        if entry is None:
            entry = self.tables[tid]
        table = entry["table"]
        owner = entry["owner"]
        sid = owner["source_id"]
        position = str(row) if end is None else f"{row}:{end}"
        ident = (
            "table_"
            + hashlib.sha256(
                (self.bundle_sha + "\0" + tid + "\0" + position + "\0" + quote).encode()
            ).hexdigest()[:32]
        )
        ref = {
            "kind": "table_range",
            "path": entry["path"],
            "table_id": tid,
            "sheet_id": table["sheet_id"],
            "row_start": row,
            "row_end": row if end is None else end,
            "column_start": table["column_start"],
            "column_end": table["column_end"],
            "revision_id": self.revision_id,
            "bundle_sha": self.bundle_sha,
        }
        if end is not None:
            ref["verification"] = "delivered_table_row_coordinates"
        return VerifiedCitation(
            claim_id=ident,
            passage_id=ident,
            source_id=sid,
            document_id=owner.get("document_id") or sid,
            chunk_id=tid,
            excerpt=quote,
            page_path="wiki/tables/" + tid + ".md",
            evidence_ref=ref,
        )

    def prepare_reused_answer(self, answer_text, evidence):
        """Check the optional composition before exposing it as the final answer."""
        old_issues, old_handles = self.unverified_citations, self.citation_handles
        try:
            citations, issues = self.citations(evidence, answer_text=answer_text)
            if not citations or issues:
                return False
            self._prepared_final_citations = (answer_text, evidence, citations, self.citation_handles)
            return True
        finally:
            self.unverified_citations, self.citation_handles = old_issues, old_handles

    def citations(self, evidence, *, answer_text=""):
        if self._prepared_final_citations:
            text, items, citations, handles = self._prepared_final_citations
            if text == answer_text and items == evidence:
                self.unverified_citations, self.citation_handles = [], handles
                return citations, []
        citations = []
        issues = []
        self.unverified_citations = []
        self.citation_handles = {}
        if not isinstance(evidence, list) or not evidence:
            # Recover explicit Markdown file/line references only after the
            # same registered-file and actual-delivery checks as other items.
            links = dict.fromkeys(
                match.groups()
                for link in _MARKDOWN_LINK.finditer(answer_text)
                if (match := _PATH_WITH_LINE.fullmatch(link[1].removeprefix("<").removesuffix(">")))
            )
            evidence = [{"path": path, "locator": "line " + line} for path, line in links]
        for number, item in enumerate(evidence):
            if not isinstance(item, dict):
                issues.append(f"{number}:INVALID_EVIDENCE")
                continue
            matched = []
            if self.table_ranges:
                from jonex_wiki.domain.reading.delivered_table_ranges import table_range_citations

                matched = table_range_citations(self, item)
            if not matched:
                path = str(item.get("path") or "")
                if path.endswith("/pdf-text-layer.json"):
                    citation = self._native_pdf_citation(item)
                elif path.endswith(".sqlite"):
                    citation = self._table_citation(item)
                else:
                    citation = self._text_citation(item)
                if citation is None:
                    matched = self._table_row_group(item)
                elif citation.evidence_ref["kind"] == "source_span" and citation.page_path.startswith("wiki/raw-tables/"):
                    matched = self._table_row_group(item) or [citation]
                else:
                    matched = [citation]
            if not matched:
                issues.append(f"{number}:LOCATION_OR_DELIVERY_NOT_CONFIRMED")
                path = item.get("path")
                locator = item.get("locator")
                if isinstance(path, str) and path:
                    self.unverified_citations.append(
                        {
                            "reported_path": path,
                            "reported_locator": locator if locator is not None else "",
                            "reported_quote": item.get("quote")
                            if isinstance(item.get("quote"), str)
                            else "",
                            "bundle_path": self._relative(path),
                            "status": "unverified",
                            "reason": "location_or_delivery_not_confirmed",
                            "revision_id": self.revision_id,
                            "bundle_sha": self.bundle_sha,
                        }
                    )
                continue
            handles = []
            for citation in matched:
                citation.handle = f"[E{len(citations) + 1}]"
                handles.append(citation.handle)
                citations.append(citation)
            self.citation_handles[number + 1] = "".join(handles)
        return citations, issues

    def remap_answer_citations(self, answer):
        """Keep model-written links only when their evidence entry verified.

        The model numbers the original evidence array; dropped entries would
        otherwise cause a later verified source to appear against the wrong
        claim. An unverified marker must never become a clickable citation.
        """
        return re.sub(
            r"\[E([0-9]+)\]",
            lambda match: self.citation_handles.get(int(match.group(1)), ""),
            answer,
        )
