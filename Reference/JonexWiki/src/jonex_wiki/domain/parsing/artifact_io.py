"""JSONL storage representation of normalized source artifacts."""

from collections.abc import Iterable
import json

from jonex_wiki.kernel.contracts import SourceArtifact


def encode_source_artifacts(artifacts: Iterable[SourceArtifact]) -> bytes:
    output = []
    for artifact in artifacts:
        payload = artifact.model_dump(mode="json")
        metadata = payload["source_metadata"]
        text = payload["text"]
        # The reference never replaces a different original slice. Small
        # duplicate values can occupy fewer bytes than the reference itself.
        if len(text) >= 32 and metadata.get("snapshot_text") == text:
            del metadata["snapshot_text"]
            metadata["snapshot_is_text"] = True
        output.append(json.dumps(payload, ensure_ascii=False) + "\n")
    return "".join(output).encode("utf-8")
