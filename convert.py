#!/usr/bin/env python3
"""Convert PDFs to EPUB via Marker OCR on Modal."""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import modal
from ebooklib import epub
from pypdf import PdfReader


# ---------------------------------------------------------------------------
# Modal interaction
# ---------------------------------------------------------------------------

CHUNK_SIZE = 25  # pages per parallel chunk


def _page_ranges(total_pages, chunk_size):
    """Split page count into chunk-sized lists, e.g. [0..49], [50..99], ..."""
    ranges = []
    for start in range(0, total_pages, chunk_size):
        end = min(start + chunk_size, total_pages)
        ranges.append(list(range(start, end)))
    return ranges


def _merge_json_results(parts):
    """Merge partial Marker JSON results into one.

    Concatenates pages and TOC entries. Pages retain their original page IDs
    so sorting restores document order.
    """
    merged = {
        "children": [],
        "block_type": parts[0].get("block_type", "Document"),
        "metadata": {"table_of_contents": [], "page_stats": []},
    }
    for part in parts:
        merged["children"].extend(part.get("children", []))
        merged["metadata"]["table_of_contents"].extend(
            part.get("metadata", {}).get("table_of_contents", [])
        )
        merged["metadata"]["page_stats"].extend(
            part.get("metadata", {}).get("page_stats", [])
        )

    def page_sort_key(page):
        m = re.search(r"/page/(\d+)/", page.get("id", ""))
        return int(m.group(1)) if m else 0
    merged["children"].sort(key=page_sort_key)

    seen = set()
    deduped_toc = []
    for entry in merged["metadata"]["table_of_contents"]:
        key = (entry.get("title", ""), entry.get("page_id"))
        if key not in seen:
            seen.add(key)
            deduped_toc.append(entry)
    merged["metadata"]["table_of_contents"] = deduped_toc

    return merged


def process_pdfs(pdf_paths, force_ocr=True, use_llm=False):
    """Send PDFs to Modal for Marker OCR, return list of JSON dicts.

    Large PDFs are split into page-range chunks and dispatched across
    parallel Modal containers for faster OCR.
    """
    Processor = modal.Cls.from_name("pdf-converter", "PDFProcessor")
    processor = Processor()

    results = []
    for path in pdf_paths:
        pdf_bytes = Path(path).read_bytes()
        total_pages = len(PdfReader(path).pages)

        if total_pages <= CHUNK_SIZE:
            print(f"Dispatching {path} ({total_pages} pages) ...")
            handle = processor.convert.spawn(
                pdf_bytes, force_ocr=force_ocr, use_llm=use_llm,
            )
            result = handle.get()
            n_pages = len(result.get("children", []))
            print(f"  ✓ {path}: {n_pages} pages extracted")
            results.append(result)
        else:
            ranges = _page_ranges(total_pages, CHUNK_SIZE)
            print(f"Dispatching {path} ({total_pages} pages) in {len(ranges)} chunks ...")
            handles = []
            for pr in ranges:
                handle = processor.convert.spawn(
                    pdf_bytes, force_ocr=force_ocr, use_llm=use_llm,
                    page_range=pr,
                )
                handles.append((pr, handle))

            parts = []
            for pr, handle in handles:
                part = handle.get()
                n = len(part.get("children", []))
                print(f"  ✓ pages {pr[0]}-{pr[-1]}: {n} pages extracted")
                parts.append(part)

            result = _merge_json_results(parts)
            total = len(result.get("children", []))
            print(f"  ✓ {path}: {total} pages merged")
            results.append(result)

    return results


# ---------------------------------------------------------------------------
# Block-tree helpers
# ---------------------------------------------------------------------------

def flatten_blocks(json_result):
    """Collect leaf blocks from Marker's JSON tree in reading order."""
    blocks = []
    for page in json_result.get("children", []):
        _collect_leaves(page, blocks)
    return blocks


def _collect_leaves(node, out):
    html = (node.get("html") or "").strip()
    children = node.get("children")

    # Blocks with self-contained HTML (no <content-ref> templates) are leaves,
    # even if they have children (e.g. Table, TableOfContents).
    if html and "<content-ref" not in html:
        out.append(node)
        return

    if children:
        for child in children:
            _collect_leaves(child, out)
    elif html:
        out.append(node)


def _block_page(block):
    """Extract the page number from a block's ID (e.g. '/page/19/Text/3' → 19)."""
    m = re.search(r"/page/(\d+)/", block.get("id", ""))
    return int(m.group(1)) if m else -1


def _merge_split_paragraphs(blocks):
    """Merge Text blocks that were split across page boundaries by Marker.

    Marker emits one Text block per page, so a paragraph spanning two pages
    becomes two <p> blocks.  This pass detects those splits and joins the
    HTML back into a single block.

    Merge signals (any one is sufficient):
      - Marker flagged the block with class="has-continuation"
      - The block's text ends with a hyphen/dash (dehyphenate on merge)
      - The block's text does not end with sentence-terminal punctuation

    Safety: only merges consecutive Text blocks from adjacent pages.
    """
    if not blocks:
        return blocks

    # Sentence-terminal punctuation, possibly followed by closing quotes/parens.
    _TERMINAL_RE = re.compile(r'[.!?:][""\u2019\u201d)\]]*\s*$')
    # Trailing hyphen/dash indicating a broken word.
    _HYPHEN_RE = re.compile(r'(\w+)[-\u00ad\u2010\u2014]\s*$')

    merged = [blocks[0]]
    merge_count = 0
    for block in blocks[1:]:
        prev = merged[-1]
        # Only merge Text→Text across a page boundary.
        if (prev.get("block_type") == "Text"
                and block.get("block_type") == "Text"
                and _block_page(block) == _block_page(prev) + 1):
            prev_html = prev.get("html", "")
            has_continuation = "has-continuation" in prev_html
            prev_text = re.sub(r"<[^>]+>", "", prev_html).strip()
            is_hyphenated = bool(_HYPHEN_RE.search(prev_text))
            lacks_terminal = not _TERMINAL_RE.search(prev_text)

            if has_continuation or is_hyphenated or lacks_terminal:
                # Extract inner content of the continuation block's <p>.
                cont_html = block.get("html", "")
                inner = re.sub(r"^\s*<p[^>]*>\s*", "", cont_html)
                inner = re.sub(r"\s*</p>\s*$", "", inner)

                if is_hyphenated:
                    # Dehyphenate: remove trailing hyphen and join directly.
                    prev["html"] = _HYPHEN_RE.sub(
                        lambda m: m.group(1), prev_html.rstrip()
                    )
                    # Remove the </p> from prev, append continuation, re-close.
                    prev["html"] = re.sub(r"\s*</p>\s*$", "", prev["html"])
                    prev["html"] += inner + "</p>"
                else:
                    # Join with a space.
                    prev["html"] = re.sub(r"\s*</p>\s*$", "", prev_html)
                    prev["html"] += " " + inner + "</p>"

                # Accumulate bboxes from continuation blocks so the
                # viewer can highlight across page boundaries.
                if block.get("bbox"):
                    extra = prev.setdefault("extra_bboxes", [])
                    extra.append({
                        "page": _block_page(block),
                        "bbox": block["bbox"],
                    })

                merge_count += 1
                continue

        merged.append(block)

    if merge_count:
        print(f"  Merged {merge_count} split paragraphs across page boundaries")
    return merged


def strip_tags(html):
    """Remove HTML tags, returning plain text."""
    return re.sub(r"<[^>]+>", "", html).strip()


def _heading_level(html):
    """Extract heading level from Marker's HTML tag (e.g. <h2>...</h2> → 2)."""
    m = re.match(r"<h(\d)", html)
    return int(m.group(1)) if m else 1


def group_sections(blocks):
    """Split a flat block list into sections at SectionHeader boundaries.

    Returns a list of dicts:
        {"title": str, "heading_level": int, "blocks": [block, ...]}.
    Every SectionHeader starts a new section.  heading_level comes from
    the HTML tag Marker emitted (h1 → 1, h4 → 4, etc.).
    """
    sections = []
    current = {"title": "", "heading_level": 1, "blocks": []}

    for block in blocks:
        html = block.get("html", "").strip()
        if not strip_tags(html):
            continue

        if "SectionHeader" in block.get("block_type", ""):
            if current["blocks"] or current["title"]:
                sections.append(current)
            current = {
                "title": strip_tags(html),
                "heading_level": _heading_level(html),
                "heading_block": block,
                "blocks": [],
            }
        else:
            current["blocks"].append(block)

    if current["blocks"] or current["title"]:
        sections.append(current)

    return [s for s in sections if s["blocks"]]


# ---------------------------------------------------------------------------
# LLM post-processing: TOC refinement
# ---------------------------------------------------------------------------

def _find_toc_block_html(json_result):
    """Find the TableOfContents block's HTML in the Marker JSON tree."""
    def _search(node):
        if node.get("block_type") == "TableOfContents":
            return node.get("html", "")
        for child in (node.get("children") or []):
            result = _search(child)
            if result:
                return result
        return None
    return _search(json_result)


def _build_llm_prompt(sections, toc_html):
    """Build the prompt for the TOC-refinement LLM call."""
    lines = []
    lines.append(
        "You are classifying OCR-detected sections of a book for EPUB "
        "table-of-contents generation."
    )
    lines.append("")

    if toc_html:
        lines.append(
            "## Authoritative table of contents\n"
            "The PDF contained an actual contents page (reproduced below as "
            "HTML). Use this as ground truth — every entry listed here should "
            "correspond to a level-1 section. Sections NOT in this table are "
            "either sub-sections (level 2) or noise (level 0).\n"
        )
        lines.append(toc_html)
        lines.append("")
    else:
        lines.append(
            "No table-of-contents page was found in the PDF. Use your best "
            "judgment based on the section titles, their ordering, and typical "
            "book structure.\n"
        )

    lines.append("## OCR-detected sections\n")
    lines.append(
        "Below are all sections the OCR detected, in document order. Each was "
        "created at a heading boundary. Many are NOT real chapters — they may "
        "be the book title, dedication, the contents page itself, running "
        "headers, sub-headings within a chapter, endnote/notes sections, or "
        "other structural noise.\n"
    )
    for i, s in enumerate(sections):
        lines.append(f"  {i}: \"{s['title']}\" ({len(s['blocks'])} content blocks)")
    lines.append("")

    lines.append("## Your task\n")
    lines.append(
        "For each section index, assign a `level`:\n"
        "  1 = top-level entry (book title, chapter, preface, dedication, contents, "
        "epilogue, acknowledgements — i.e. front/back matter and entries "
        "from the contents page)\n"
        "  2 = sub-section within a chapter (significant heading that should "
        "appear nested under its parent chapter in the TOC)\n"
        "  0 = not a TOC entry at all — noise like repeated running headers. "
        "Level-0 sections get merged into the preceding chapter.\n"
    )
    lines.append(
        "Per-chapter endnotes or notes sections that appear after each chapter "
        "should be level 2 (they belong to the preceding chapter). A single "
        "consolidated notes/endnotes section at the end of the book covering "
        "all chapters should be level 1.\n"
    )
    lines.append(
        "Match section titles to contents-page entries by meaning, not exact "
        "string match (OCR may have introduced case differences, extra "
        "whitespace, or slight wording variations).\n"
    )
    lines.append(
        "Respond with ONLY a JSON object, no other text. Format:\n"
        '{"sections": [{"index": 0, "level": 0}, {"index": 1, "level": 1}, ...]}'
    )
    return "\n".join(lines)


TOC_SCHEMA = json.dumps({
    "type": "object",
    "properties": {
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "level": {"type": "integer"},
                },
                "required": ["index", "level"],
            },
        },
    },
    "required": ["sections"],
})


def refine_toc_with_llm(sections, json_results):
    """Use local Claude CLI to classify sections into a proper TOC hierarchy.

    Shells out to `claude -p` with structured output. Returns sections with
    updated heading_level values. Sections classified as level 0 are merged
    into the preceding real chapter.
    """
    # Find the TableOfContents block from any result
    toc_html = None
    for result in json_results:
        toc_html = _find_toc_block_html(result)
        if toc_html:
            break

    prompt = _build_llm_prompt(sections, toc_html)

    print("\nRefining TOC structure via local Claude...")
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    result = subprocess.run(
        [
            "claude", "-p",
            "--model", "sonnet",
            "--no-session-persistence",
        ],
        input=prompt,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )

    if result.returncode != 0:
        print(f"  Warning: Claude CLI failed (rc={result.returncode}), "
              "using original sections")
        if result.stderr:
            print(f"  stderr: {result.stderr[:500]}")
        if result.stdout:
            print(f"  stdout: {result.stdout[:500]}")
        return sections

    # Extract JSON from the response (model may include markdown fences)
    stdout = result.stdout.strip()
    json_match = re.search(r"```json\s*(.*?)\s*```", stdout, re.DOTALL)
    if json_match:
        stdout = json_match.group(1)
    elif stdout.startswith("{"):
        pass  # already raw JSON
    else:
        # Try to find a JSON object anywhere in the output
        json_match = re.search(r"\{.*\}", stdout, re.DOTALL)
        if json_match:
            stdout = json_match.group(0)

    try:
        response = json.loads(stdout)
    except json.JSONDecodeError as e:
        print(f"  Warning: failed to parse Claude output as JSON: {e}")
        print(f"  stdout: {result.stdout[:500]}")
        return sections

    level_map = {e["index"]: e["level"] for e in response.get("sections", [])}
    # Apply LLM-assigned levels. Level-0 sections stay as separate pages
    # but are excluded from the navigation TOC.
    for i, section in enumerate(sections):
        section["heading_level"] = level_map.get(i, section.get("heading_level", 1))

    print(f"  {len(sections)} sections refined")
    for s in sections:
        lvl = s["heading_level"]
        tag = "---" if lvl == 0 else f"L{lvl}"
        prefix = "  " * max(lvl, 0)
        print(f"  {prefix}[{tag}] {s['title'][:60]}")

    return sections


def merge_non_chapter_sections(sections):
    """Merge non-chapter sections into the preceding chapter.

    Only level-1 sections (chapters) get their own EPUB page.  Level-0
    (noise) and level-2 (sub-sections) are folded into the preceding
    level-1 section with their title demoted to an <h3> sub-heading.

    Non-chapter sections at the very start (no preceding chapter) are
    kept as-is.
    """
    if not sections:
        return sections

    merged = []
    for section in sections:
        if section["heading_level"] == 1 or not merged:
            merged.append(section)
            continue

        prev = merged[-1]
        demoted = {
            "block_type": "SectionHeader",
            "html": f"<h3>{section['title']}</h3>",
        }
        hblock = section.get("heading_block")
        if hblock:
            demoted["id"] = hblock.get("id", "")
            if hblock.get("bbox"):
                demoted["bbox"] = hblock["bbox"]
        prev["blocks"].append(demoted)
        prev["blocks"].extend(section["blocks"])

    count = len(sections) - len(merged)
    if count:
        print(f"  Merged {count} non-chapter sections into preceding chapters")
    return merged


# ---------------------------------------------------------------------------
# EPUB construction
# ---------------------------------------------------------------------------

STYLESHEET = """\
body {
    font-family: Georgia, "Times New Roman", serif;
    line-height: 1.6;
    margin: 1em;
}
h1, h2, h3 {
    text-align: center;
    margin-top: 1.5em;
    margin-bottom: 0.8em;
}
p {
    text-indent: 1.5em;
    margin: 0.2em 0;
}
.footnote {
    font-size: 0.85em;
    margin-top: 1.5em;
    border-top: 1px solid #ccc;
    padding-top: 0.5em;
}
table {
    border-collapse: collapse;
    margin: 1em auto;
}
td, th {
    border: 1px solid #999;
    padding: 0.4em 0.8em;
}
"""


def _build_hierarchical_toc(chapters):
    """Build a nested EPUB ToC from (chapter, heading_level) pairs.

    Level-0 entries are excluded from the TOC (they still appear in the
    spine as pages).  Level-1 entries are top-level; level-2+ entries
    nest under the preceding level-1 entry.
    """
    toc = []
    i = 0
    while i < len(chapters):
        ch, level = chapters[i]
        if level <= 0:
            i += 1
            continue
        link = epub.Link(ch.file_name, ch.title, ch.file_name)
        if level <= 1:
            # Collect subsequent sub-sections (level > 1, skip level 0)
            children = []
            j = i + 1
            while j < len(chapters):
                _, sub_level = chapters[j]
                if sub_level <= 0:
                    j += 1
                    continue
                if sub_level <= 1:
                    break
                sub_ch, _ = chapters[j]
                children.append(
                    epub.Link(sub_ch.file_name, sub_ch.title, sub_ch.file_name)
                )
                j += 1
            if children:
                toc.append((epub.Section(ch.title, href=ch.file_name), children))
            else:
                toc.append(link)
            i = j
        else:
            # Orphan sub-section with no preceding h1 — include at top level
            toc.append(link)
            i += 1
    return toc


def build_epub(sections, output_path, metadata=None):
    """Assemble an EPUB 3 file from structured sections."""
    meta = metadata or {}
    book = epub.EpubBook()
    book.set_identifier(meta.get("identifier", "pdf-convert"))
    book.set_title(meta.get("title", "Converted Document"))
    book.set_language(meta.get("language", "en"))
    for author in meta.get("authors", []):
        book.add_author(author)

    # Set cover image if provided
    cover_path = meta.get("cover")
    if cover_path and Path(cover_path).exists():
        cover_bytes = Path(cover_path).read_bytes()
        cover_name = Path(cover_path).name
        book.set_cover(cover_name, cover_bytes, create_page=True)
        print(f"  Cover image: {cover_name}")

    style = epub.EpubItem(
        uid="style",
        file_name="style/default.css",
        media_type="text/css",
        content=STYLESHEET.encode(),
    )
    book.add_item(style)

    chapters = []
    image_count = 0
    block_counter = 0
    block_map = {}  # block-NNNN → {chapter, page, bbox}

    def _inject_block_id(html, page=None, chapter_file=None, bbox=None,
                         extra_bboxes=None):
        nonlocal block_counter
        bid = f"block-{block_counter:04d}"
        block_counter += 1
        entry = {"chapter": chapter_file, "page": page}
        if bbox:
            entry["bbox"] = bbox
        if extra_bboxes:
            entry["extra_bboxes"] = extra_bboxes
        block_map[bid] = entry
        return re.sub(r"^(<\w+)", rf'\1 data-block-id="{bid}"', html, count=1)

    for i, section in enumerate(sections):
        title = section["title"] or f"Section {i + 1}"
        chapter_file = f"section_{i:03d}.xhtml"
        ch = epub.EpubHtml(
            title=title,
            file_name=chapter_file,
            lang="en",
        )

        hblock = section.get("heading_block")
        parts = [_inject_block_id(f"<h2>{title}</h2>",
                                  page=_block_page(hblock) if hblock else None,
                                  chapter_file=chapter_file,
                                  bbox=hblock.get("bbox") if hblock else None)]
        footnotes = []

        for block in section["blocks"]:
            bt = block.get("block_type", "")
            html = block.get("html", "")
            if not html:
                continue

            page = _block_page(block)

            # Embed images referenced by this block
            for img_name, img_data in (block.get("images") or {}).items():
                raw = _decode_image_data(img_data)
                if raw:
                    fname = f"images/img_{image_count:04d}.png"
                    image_count += 1
                    img_item = epub.EpubItem(
                        uid=fname.replace("/", "_"),
                        file_name=fname,
                        media_type="image/png",
                        content=raw,
                    )
                    book.add_item(img_item)
                    html = html.replace(img_name, fname)

            html = _inject_block_id(html, page=page,
                                    chapter_file=chapter_file,
                                    bbox=block.get("bbox"),
                                    extra_bboxes=block.get("extra_bboxes"))
            if "Footnote" in bt:
                footnotes.append(html)
            else:
                parts.append(html)

        if footnotes:
            parts.append('<div class="footnote">')
            parts.extend(footnotes)
            parts.append("</div>")

        ch.content = "\n".join(parts)
        ch.add_item(style)
        book.add_item(ch)
        chapters.append((ch, section.get("heading_level", 1)))

    book.toc = _build_hierarchical_toc(chapters)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav"] + [ch for ch, _ in chapters]

    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    epub.write_epub(str(output_path), book, {})
    print(f"Wrote {output_path}")

    # Write block-to-page mapping for the viewer
    map_path = Path(output_path).parent / "blocks.json"
    map_path.write_text(json.dumps(block_map, indent=2))
    print(f"Wrote {map_path}")


def _decode_image_data(data):
    """Decode base64 or data-URL image to bytes."""
    if isinstance(data, bytes):
        return data
    if not isinstance(data, str):
        return None
    if data.startswith("data:"):
        _, encoded = data.split(",", 1)
        return base64.b64decode(encoded)
    return base64.b64decode(data)


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------

def load_metadata(input_dir):
    """Load metadata from inputs/<name>/metadata.md frontmatter.

    Returns a dict with keys like title, author, cover (resolved to abs path).
    """
    meta_path = Path(input_dir) / "metadata.md"
    if not meta_path.exists():
        return {}

    text = meta_path.read_text()
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
    if not m:
        return {}

    # Simple key: value parsing (no nested YAML needed).
    data = {}
    for line in m.group(1).strip().splitlines():
        key, _, val = line.partition(":")
        val = val.strip().strip('"').strip("'")
        if key.strip() and val:
            data[key.strip()] = val

    # Resolve cover path relative to input dir.
    if data.get("cover"):
        cover_path = Path(input_dir) / data["cover"]
        if cover_path.exists():
            data["cover"] = str(cover_path)
        else:
            print(f"  Warning: cover image not found: {cover_path}")
            del data["cover"]

    return data


def extract_metadata(json_results, file_meta=None):
    """Pull metadata from Marker output, with file metadata taking priority."""
    meta = {"language": "en", "authors": [], "title": "Converted Document"}

    # Auto-detect title from first TOC entry
    for result in json_results:
        toc = result.get("metadata", {}).get("table_of_contents", [])
        if toc:
            meta["title"] = toc[0].get("title", "").strip().replace("\n", " ")
            break

    # Apply file metadata overrides
    fm = file_meta or {}
    if fm.get("title"):
        meta["title"] = fm["title"]
    if fm.get("author"):
        meta["authors"] = [fm["author"]]
    if fm.get("cover"):
        meta["cover"] = fm["cover"]

    return meta


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="PDF → EPUB via Marker OCR",
        usage="%(prog)s inputs/<name> [--from-json] [--json] [--edit]",
    )
    ap.add_argument("input", help="Input directory (e.g. inputs/shattered)")
    ap.add_argument("--from-json", action="store_true", dest="from_json",
                    help="Skip OCR, build EPUB from existing data.json")
    ap.add_argument("--json", action="store_true", dest="json_only",
                    help="Only produce JSON (skip EPUB stitching)")
    ap.add_argument("--edit", action="store_true",
                    help="Auto-run edit.py after EPUB generation if annotations exist")
    args = ap.parse_args()

    input_dir = Path(args.input)
    stem = input_dir.name
    pdf_path = input_dir / f"{stem}.pdf"
    out_dir = Path("outputs") / stem
    json_path = out_dir / "data.json"
    epub_path = out_dir / f"{stem}-unedited.epub"

    # --- Step 0: Load metadata from metadata.md ---
    file_meta = load_metadata(input_dir)

    # --- Step 1: Obtain JSON (Modal OCR or cache) ---
    if args.from_json:
        if not json_path.exists():
            sys.exit(f"data.json not found: {json_path}")
        print(f"Loading {json_path} ...")
        json_results = [json.loads(json_path.read_text())]
    else:
        if not pdf_path.exists():
            sys.exit(f"PDF not found: {pdf_path}")
        json_results = process_pdfs([str(pdf_path)], use_llm=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(
            json_results[0] if len(json_results) == 1 else json_results,
            indent=2,
        ))
        print(f"JSON saved to {json_path}")

    if args.json_only:
        return

    # --- Step 2: Metadata ---
    metadata = extract_metadata(json_results, file_meta=file_meta)

    # --- Step 3: Flatten → section → EPUB ---
    all_blocks = []
    for result in json_results:
        all_blocks.extend(flatten_blocks(result))
    all_blocks = _merge_split_paragraphs(all_blocks)

    sections = group_sections(all_blocks)

    print(f"\n{len(all_blocks)} blocks → {len(sections)} sections")
    for s in sections:
        print(f"  [{len(s['blocks']):3d} blocks] {s['title'][:70]}")

    # --- Step 3b: LLM-based TOC refinement ---
    sections = refine_toc_with_llm(sections, json_results)
    sections = merge_non_chapter_sections(sections)

    # --- Step 4: Build EPUB ---
    build_epub(sections, epub_path, metadata)

    # --- Step 5: Auto-fix if annotations exist ---
    if args.edit and (out_dir / "edits").is_dir():
        print(f"\nRunning fix pass ({out_dir / 'edits'} found)...")
        subprocess.run([sys.executable, "edit.py", str(input_dir)])


if __name__ == "__main__":
    main()
