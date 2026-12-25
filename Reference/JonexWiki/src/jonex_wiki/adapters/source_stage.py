"""A private writing candidate can pin unchanged files instead of linking twice.

Never publish this descriptor. Its parent must be a regular, sealed version
in the very same compile root. A retry with a retired parent rebuilds the stage.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path

from jonex_wiki.kernel.telemetry import count_work

KEY = "staged_parent_v1"
INPUT_KEY = "compiler_input_base_v1"
PREFIXES = ("wiki/", "json-shards/state/compiler/", "json-shards/query/source_relations/")


def eligible(path):
    return (path.startswith(PREFIXES) and not path.endswith("/index.md")
            and "\\" not in path and all(p not in {"", ".", ".."} for p in path.split("/")))


class ParentFiles:
    def __init__(self, view, descriptor):
        from .bundle_view import DirectoryBundleView
        if (view._dir.parent.name != "staging" or view._index.get("private_source") is not True
                or not isinstance(descriptor, dict)):
            raise ValueError("invalid private source descriptor")
        name = descriptor.get("sha")
        paths = descriptor.get("paths")
        if (not isinstance(name, str) or not re.fullmatch("[0-9a-f]{64}", name)
                or not isinstance(paths, list) or not paths
                or not all(isinstance(p, str) and eligible(p) for p in paths)
                or paths != sorted(set(paths))):
            raise ValueError("invalid staged parent paths")
        root = view._dir.parent.parent / "versions" / name
        if (root.parent.is_symlink() or root.is_symlink() or not root.is_dir()
                or (root / "indexes").is_symlink() or (root / "indexes/manifest.json").is_symlink()):
            raise ValueError("staged parent unavailable")
        parent = DirectoryBundleView(tenant_id=view.tenant_id, context_id=view.context_id, revision_dir=root)
        if (parent.manifest_hash != name or parent._index.get("private_source")
                or (parent.tenant_id, parent.context_id) != (view.tenant_id, view.context_id)
                or parent.revision_id != view._revision_raw.get("parent_revision")):
            raise ValueError("staged parent identity mismatch")
        parent.verify_manifest_identity()
        members = view._manifest_raw["files"]
        old = parent._manifest_raw["files"]
        if any(p not in members or old.get(p) != members[p] for p in paths):
            raise ValueError("staged parent member mismatch")
        if "fact-overlay.json" in old:
            # Staging inherits storage bytes only. The public effective
            # projection must never be substituted for compiler inputs.
            from .fact_overlay import _base
            parent = _base(parent)
            if any(parent._manifest_raw["files"].get(p) != members[p] for p in paths):
                raise ValueError("invalid staged storage member")
        self.parent = parent
        self.paths = frozenset(paths)

    def _walk(self, skip=()):
        # A parent may itself be a compact human edition. Its two shared
        # roots are verified by the layer reader. Disallow interior symlinks.
        from .editor_layer import shared_directories
        parent = self.parent
        shared = shared_directories(parent._dir, parent._manifest_raw["files"])
        dirs = {}
        for name in self.paths:
            if name in skip:
                continue
            if parent._pack(name) is not None:
                src = Path(parent.verified_file_path(name))
                yield name, src, src.lstat()
                continue
            folder, leaf = name.rsplit("/", 1)
            if folder not in dirs:
                prefix, *rest = folder.split("/")
                d = shared.get(prefix, parent._dir / prefix)
                if d.is_symlink():
                    raise ValueError("invalid source directory")
                for segment in rest:
                    d = d / segment
                    if d.is_symlink():
                        raise ValueError("invalid source directory")
                dirs[folder] = d
            src = dirs[folder] / leaf
            info = src.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("invalid staged source")
            yield name, src, info

    def verify(self):
        parent = self.parent
        files = parent._manifest_raw["files"]
        for name, _, info in self._walk():
            if not parent.has_verified_file(name, files[name], info):
                parent.verified_file_path(name)
        count_work("stage_parent_members_verified", len(self.paths))

    def checkout(self, destination, *, skip=()):
        """Install exactly the requested members in a standalone output."""
        from .bundle_view import remember_verified_file
        parent = self.parent
        files = parent._manifest_raw["files"]
        created = set()
        for name, source, before in self._walk(skip):
            target = destination / name
            if target.parent not in created:
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.parent.resolve().is_relative_to(destination.resolve()):
                    raise ValueError("invalid checkout path")
                created.add(target.parent)
            digest = files[name]
            if not parent.has_verified_file(name, digest, before):
                parent.verified_file_path(name)
            try:
                os.link(source, target, follow_symlinks=False)
            except FileExistsError:
                raise ValueError("staged source member collision") from None
            except OSError:
                raw = parent.read_bytes(name)
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError("invalid checkout bytes")
                with target.open("xb") as out:
                    out.write(raw)
                count_work("stage_fallback_copies")
            else:
                after = target.lstat()
                if (parent._file_identity(before)[:-1] != parent._file_identity(after)[:-1]
                        or not stat.S_ISREG(after.st_mode)):
                    raise ValueError("staged parent changed during checkout")
                remember_verified_file(parent._file_identity(after), digest)
                count_work("stage_links_installed")


def input_anchor(source):
    """Share immutable pre-edit material within this KB's private snapshots.

    Always compare to the full anchor, never the most recent sparse snapshot.
    Missing acceleration data falls back to an independent input checkout.
    """
    from jonex_wiki.domain.reading.authored_edits import compiler_input
    inherited = source._inherited
    try:
        base = compiler_input(inherited.parent)
        if isinstance(base._inherited, InputFiles):
            base = base._inherited.parent
        if (base._dir.parent.name != "authored-input" or base._inherited
                or not base._index.get("private_source") or base._index.get("file_layout")
                or base._dir.parent != source._dir.parent.parent / "authored-input"
                or base._dir.is_symlink() or base._dir.parent.is_symlink()
                or base.manifest_hash == source.manifest_hash):
            return None, ()
        base.verify_manifest_identity()
        old, new = base._manifest_raw["files"], source._manifest_raw["files"]
        shared = frozenset(p for p in inherited.paths if old.get(p) == new[p])
        return base, shared
    except (OSError, KeyError, TypeError, ValueError):
        return None, ()


class InputFiles(ParentFiles):
    """A compiler snapshot points to one immutable *private* full input.

    This is independent of public history retention. Only byte-identical
    members are allowed. The complete snapshot hash is still the ordinary
    flat hash and a publisher can never activate this descriptor.
    """
    def __init__(self, view, descriptor):
        from .bundle_view import DirectoryBundleView
        import json
        if (view._dir.parent.name != "authored-input" or view._dir.parent.is_symlink()
                or view._dir.is_symlink() or KEY in view._index or not isinstance(descriptor, dict)
                or view._index.get("private_source") is not True):
            raise ValueError("invalid compiler input location")
        name, paths = descriptor.get("sha"), descriptor.get("paths")
        if (not isinstance(name, str) or not re.fullmatch("[0-9a-f]{64}", name)
                or name == view.manifest_hash or not isinstance(paths, list) or not paths
                or not all(isinstance(p, str) and eligible(p) for p in paths)
                or sorted(set(paths)) != paths):
            raise ValueError("invalid compiler input paths")
        root = view._dir.parent / name
        index = root / "indexes/manifest.json"
        if (root.is_symlink() or index.parent.is_symlink() or index.is_symlink()
                or (root / "revision.json").is_symlink()):
            raise ValueError("invalid compiler anchor")
        header = json.loads(index.read_bytes())
        if INPUT_KEY in header or KEY in header or header.get("file_layout"):
            raise ValueError("invalid compiler input chain")
        parent = DirectoryBundleView(tenant_id=view.tenant_id, context_id=view.context_id, revision_dir=root)
        parent.verify_manifest_identity()
        files, members = parent._manifest_raw["files"], view._manifest_raw["files"]
        if (parent.manifest_hash != name or not parent._index.get("private_source")
                or (parent.tenant_id, parent.context_id) != (view.tenant_id, view.context_id)
                or any(p not in members or files.get(p) != members[p] for p in paths)):
            raise ValueError("compiler input anchor mismatch")
        self.parent, self.paths = parent, frozenset(paths)
