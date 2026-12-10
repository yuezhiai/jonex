"""Project persisted span/asset relationships without assuming index equivalence."""


def project_content_items(native_spans, chunks, chunk_spans, assets, doc_id, parse_source, *, image_proofs=None):
    from collections import defaultdict

    links, descriptions = defaultdict(set), defaultdict(list)
    asset_by_index = {int(a["image_idx"]): a for a in assets}
    for chunk in chunks:
        params = parse_source(chunk.file_source).params
        if params.get("ctype") not in {"image", "chart"}:
            continue
        if isinstance(params.get("image_idx"), bool):
            continue
        try:
            index = int(params["image_idx"])
        except (KeyError, TypeError, ValueError):
            continue
        if index < 0:
            continue
        if chunk.content not in descriptions[index]:
            descriptions[index].append(chunk.content)
        for span in chunk_spans.get((doc_id, chunk.chunk_index), []):
            if span.span_type in {"image", "chart"}:
                links[span.span_id].add(index)
    items, gaps, image_assets = [], [], {}
    for span in native_spans:
        item = {"type": span.span_type, "page_idx": span.page_idx, "bbox": span.bbox,
                "content_index": span.content_index, "text_level": span.text_level,
                "time_start": span.time_start, "time_end": span.time_end,
                "evidence_kind": "parsed_observation", "processor": "jonex_anything.persisted_span"}
        item["table_body" if span.span_type == "table" else "text"] = span.text or ""
        if span.caption:
            item["table_caption" if span.span_type == "table" else "caption"] = span.caption
        if span.footnote:
            item["table_footnote" if span.span_type == "table" else "footnote"] = span.footnote
        if span.list_items:
            item["list_items"] = span.list_items
        if span.span_type in {"image", "chart"}:
            candidates = links.get(span.span_id, set())
            if len(candidates) == 1 and next(iter(candidates)) in asset_by_index:
                index = next(iter(candidates));asset = asset_by_index[index]
                item.update(image_idx=index, img_path=f'images/img_{index}.{asset["ext"]}', asset_binding="persisted_chunk_span")
                if descriptions[index]:
                    item["description"] = "\n".join(descriptions[index])
                    item["evidence_kind"] = "caption_and_generated_description"
            proof = (image_proofs or {}).get(str(span.content_index))
            if proof:
                if "img_path" not in item:
                    suffix = proof["path"].rsplit(".", 1)[1].lower()
                    item.update(img_path=f"images/parsed_{span.content_index}.{suffix}",
                                asset_binding="producer_parse_checksum")
                image_assets[item["img_path"]] = proof
            elif "img_path" not in item:
                item["asset_binding"] = "unresolved"
                gaps.append(f"image_asset_binding_unresolved:span={span.span_id}")
        items.append(item)
    return items, gaps, image_assets
