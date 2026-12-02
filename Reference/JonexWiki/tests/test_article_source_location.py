import hashlib
import json

from jonex_wiki.domain.reading.bundle_reader import read_page


ARTICLE = "articles/authored/example.md"
SOURCE = "../../sources/articles/one.md"
QUOTE = "The reference passage describes the inspection step."


def publish(root, content, blocks):
    snapshot = "\n\n".join(text for text, _ in blocks)
    files = {
        ARTICLE: "# An article\n\n" + content,
        "articles/authored/index.md": "# Contents\n\n- [An article](example.md)",
        "query/navigation.json": json.dumps({"page_index": {}, "page_graph": {}}),
        "sources/registry.json": json.dumps({"sources": [{"source_id": "one", "document_id": "doc-one"}]}),
        "sources/articles/one.md": snapshot,
        "sources/digests/one.json": json.dumps({"source_id": "one", "source_metadata": {
            "chunks": [{"metadata": {
                "char_start": 0, "char_end": len(snapshot), "snapshot_text": snapshot,
                "source_locations": [
                    {**metadata, "raw_item": {"type": "text", "text": text}}
                    for text, metadata in blocks
                ],
            }}],
        }}),
    }
    hashes = {}
    for name, value in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
        hashes[name] = hashlib.sha256(value.encode()).hexdigest()
    manifest = root / "indexes/manifest.json"
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"files": hashes, "bundle_sha": "a" * 64}))
    return read_page(root, ARTICLE)


def test_quote_uses_verified_pdf_page_box_and_context(tmp_path):
    page = publish(tmp_path, f"[“{QUOTE}”]({SOURCE})", [
        ("A paragraph on page one.", {"page_number": 1}),
        ("The paragraph before the quote.", {"page_number": 7}),
        (QUOTE, {"page_number": 7, "bbox": [10, 20, 300, 220]}),
        ("The following paragraph.", {"page_number": 7}),
    ])
    [(href, locator)] = page["source_links"].items()
    assert href in page["body"]
    assert locator["page_number"] == 7
    assert locator["spans"] == [{"page_idx": 6, "bbox": [10, 20, 300, 220], "origin": "top-left"}]
    assert any("paragraph before" in row["text"] for row in locator["context_segments"])
    assert [row["text"] for row in locator["context_segments"] if row["highlight"]] == [QUOTE]


def test_repeated_quote_opens_original_without_inventing_a_location(tmp_path):
    page = publish(tmp_path, f"[“{QUOTE}”]({SOURCE})", [
        (QUOTE, {"page_number": 1}), (QUOTE, {"page_number": 2}),
    ])
    assert "#wiki-source/doc-one" in page["body"]
    assert page["source_links"] == {}


def test_time_hint_seeks_to_recorded_cue(tmp_path):
    page = publish(tmp_path, f"[Recording 00:23]({SOURCE})", [
        ("An earlier segment.", {"time_start": 1, "time_end": 4}),
        ("The selected part of the recording.", {"time_start": 22, "time_end": 26}),
    ])
    [locator] = page["source_links"].values()
    assert locator["time_start"] == 23 and locator["time_end"] == 26
    assert locator["context_segments"] == [
        {"text": "The selected part of the recording.", "highlight": False}
    ]
