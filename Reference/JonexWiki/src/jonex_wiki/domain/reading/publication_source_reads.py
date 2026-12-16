"""Match complete original-file output against the registered publication."""

from io import StringIO
from pathlib import Path
import shlex


def numbered_file_output(output):
    """Recover a displayed sequential line-numbered file without guessing gaps."""
    body = output.rsplit("\nOutput:\n", 1)[-1].removeprefix("Output:\n")
    if not body.startswith("     1\t"):
        return None
    lines = []
    for number, line in enumerate(StringIO(body), 1):
        prefix = f"{number:6d}\t"
        if not line.startswith(prefix):
            return None
        lines.append(line[len(prefix):])
    return "".join(lines)


def _cat_mode(command, root, path):
    wrapper = shlex.split(command)
    if len(wrapper) == 3 and wrapper[0] in {"/bin/bash", "/bin/sh"} and wrapper[1] in {"-c", "-lc"}:
        command = wrapper[2]
    lexer = shlex.shlex(command, posix=True, punctuation_chars="&;|<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    steps = [[]]
    for token in lexer:
        if token == "&&":
            steps.append([])
        elif token and all(char in "&;|<>" for char in token):
            return None
        else:
            steps[-1].append(token)
    cwd = None
    for step in steps[:-1]:
        if len(step) == 2 and step[0] == "cd" and Path(step[1]).is_absolute():
            cwd = Path(step[1]).resolve()
        elif not step or step[0] not in {"ls", "wc"}:
            return None
    last = steps[-1]
    if len(last) == 2 and last[0] == "cat":
        mode = "plain"
    elif len(last) == 3 and last[:2] in (["cat", "-n"], ["nl", "-ba"]):
        mode = "numbered"
    elif len(last) == 4 and last[:3] == ["nl", "-b", "a"]:
        mode = "numbered"
    else:
        return None
    operand = Path(last[-1])
    if not operand.is_absolute():
        if cwd != root or ".." in operand.parts:
            return None
        operand = cwd / operand
    return mode if operand.resolve() == root / path else None


def complete_source_read(root, path, text, outputs):
    """Match the whole file and, for numbered reads, every line number."""
    for command, output in outputs:
        try:
            mode = _cat_mode(command, root, path)
        except (OSError, RuntimeError, ValueError):
            continue
        if mode == "plain" and output.endswith(text):
            return True
        if mode == "numbered":
            numbered = "".join(f"{n:6d}\t{line}" for n, line in enumerate(StringIO(text), 1))
            if output.endswith(numbered):
                return True
    return False
