"""A query-local evidence checklist, updated through the Agent's existing shell tool."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import sys

_PREFIX = "Wiki evidence update: "
_MAX_BYTES = 4096
_MAX_ITEMS = 12
_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}").fullmatch


def install_evidence_command(package):
    script = package / "agent_evidence_state.py"
    shutil.copyfile(__file__, script)
    command = package / "wiki-evidence"
    command.write_text(
        "#!/bin/sh\nexec " + shlex.join([sys.executable, "-E", "-s", "-B", str(script)]) + ' "$@"\n',
        encoding="utf-8",
    )
    command.chmod(0o500)
    return command


def _parse(text):
    if not isinstance(text, str) or len(text.encode("utf-8")) > _MAX_BYTES:
        raise ValueError("Evidence update exceeds the configured size limit.")
    data = json.loads(text)
    if not isinstance(data, dict) or not data or data.keys() - {"items", "drop", "finish"}:
        raise ValueError("Use items, drop, or finish.")
    items, drop = data.get("items", []), data.get("drop", [])
    if not isinstance(items, list) or not isinstance(drop, list) or len(items) + len(drop) > _MAX_ITEMS:
        raise ValueError("Too many checklist changes.")
    if not all(isinstance(item, str) and _ID(item) for item in drop):
        raise ValueError("Drop entries must be checklist IDs.")
    for item in items:
        if (not isinstance(item, dict) or item.keys() - {"id", "need", "status", "note"}
                or not isinstance(item.get("id"), str) or not _ID(item["id"])):
            raise ValueError("Use an id and any changed checklist fields.")
        limits = {"need": 180, "status": 40, "note": 320}
        for field in limits.keys() & item.keys():
            if not isinstance(item[field], str) or len(item[field]) > limits[field]:
                raise ValueError("Checklist entries must be short text.")
    finish = data.get("finish")
    if "finish" in data and (not isinstance(finish, str) or not 1 <= len(finish.strip()) <= 160):
        raise ValueError("Use a short reason to request a higher-effort answer.")
    return data


def _render_update(update):
    return _PREFIX + json.dumps(update, ensure_ascii=False, separators=(",", ":"))


class AgentEvidenceState:
    def __init__(self, command, *, max_final_tokens):
        self.command = command
        self.max_final_tokens = max_final_tokens
        self.items = {}
        self.seen = set()
        self.finish_sent = False

    def _updates(self, messages):
        commands = {}
        for message in messages:
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                if function.get("name") != "exec_command":
                    continue
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except (ValueError, TypeError):
                    continue
                if isinstance(arguments, dict) and isinstance(arguments.get("cmd"), str):
                    commands[call.get("id")] = arguments["cmd"]
            if message.get("role") != "tool" or not isinstance(message.get("content"), str):
                continue
            call_id = message.get("tool_call_id")
            command = commands.get(call_id, "")
            if not call_id or call_id in self.seen or self.command not in command:
                continue
            try:
                words = shlex.split(command)
                if len(words) == 3 and words[:2] in (["/bin/bash", "-lc"], ["/bin/sh", "-c"],
                                                     ["/bin/bash", "-c"], ["/bin/sh", "-lc"]):
                    words = shlex.split(words[2])
                if len(words) != 2 or words[0] != self.command:
                    continue
                update = _parse(words[1])
                if _render_update(update) not in message["content"].splitlines():
                    continue
            except (ValueError, UnicodeError):
                continue
            self.seen.add(call_id)
            yield message, update

    def _apply(self, update):
        changed = {k: v for k, v in self.items.items() if k not in update.get("drop", [])}
        for item in update.get("items", []):
            key = item["id"]
            next_item = {**changed.get(key, {"status": "pending"}), **item}
            if not next_item.get("need", "").strip():
                return "Give new checklist items a short description."
            changed[key] = next_item
        if len(changed) > _MAX_ITEMS:
            return "Evidence checklist is full. Combine or drop an obsolete item."
        self.items = changed
        return None

    def snapshot(self):
        return [dict(item) for item in self.items.values()]

    def prepare(self, chat):
        finish = None
        for message, update in self._updates(chat["messages"]):
            error = self._apply(update) if "items" in update or "drop" in update else None
            finish = update.get("finish") or finish
            if "finish" in update:
                message["content"] = error or "Higher-effort final answer requested."
            else:
                message["content"] = error or "Evidence checklist updated."
        snapshot = self.snapshot()
        if finish and not self.finish_sent:
            self.finish_sent = True
            chat.pop("tools", None)
            chat.update(tool_choice="none", thinking={"type": "enabled"},
                        reasoning_effort="high", evidence_finish_reason=finish)
            limit = chat.get("max_tokens")
            chat["max_tokens"] = min(limit, self.max_final_tokens) if limit else self.max_final_tokens
            chat["messages"].append({"role": "system", "content": (
                "Finish with the requested answer using the available evidence. "
                "State any uncertainty that matters to the answer."
            )})
        if snapshot:
            chat["messages"].append({"role": "user", "content": json.dumps(
                {"current_evidence_checklist": snapshot}, ensure_ascii=False, separators=(",", ":"),
            )})


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ValueError("Supply one JSON evidence update.")
        print(_render_update(_parse(sys.argv[1])))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
