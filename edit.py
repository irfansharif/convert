#!/usr/bin/env python3
"""Apply annotation-based fixes to an EPUB via local Claude CLI.

Usage:
    python edit.py inputs/shattered [--force]

Infers outputs/<slug>/<slug>-unedited.epub from the input directory. Reads
annotations from outputs/<slug>/edits/*.md, uses Claude to apply each
instruction to the matching HTML element, and writes <slug>.epub.
"""

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ebooklib import epub


# ---------------------------------------------------------------------------
# ANSI styling (solarized-dark friendly)
# ---------------------------------------------------------------------------

def _cols():
    return shutil.get_terminal_size((80, 24)).columns

# Solarized base tones
_DIM       = "\033[2m"          # dim / faint
_BOLD      = "\033[1m"
_RESET     = "\033[0m"
_YELLOW    = "\033[33m"         # solarized yellow  — labels
_CYAN      = "\033[36m"         # solarized cyan    — diff headers / @@
_GREEN     = "\033[32m"         # solarized green   — additions
_RED       = "\033[31m"         # solarized red     — deletions
_BLUE      = "\033[34m"         # solarized blue    — tool use
_BASE01    = "\033[90m"         # bright-black (solarized base01) — context lines


# ---------------------------------------------------------------------------
# Annotation parsing
# ---------------------------------------------------------------------------

def _window_hash(html):
    """Short hash of window HTML, used as a cache key."""
    return hashlib.sha256(html.encode()).hexdigest()[:16]


def parse_annotation(path):
    """Parse a single annotation .md file into a dict.

    Expected format:
        ---
        chapter: section_003.xhtml
        block_id: block-0047
        anchor: "some text content"
        window_hash: <hex>          (added after first LLM run)
        ---

        Instruction text here.

        --- diff ---
        <unified diff>
        --- result ---
        <fixed html>
    """
    text = path.read_text()
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.DOTALL)
    if not m:
        return None

    frontmatter, rest = m.group(1), m.group(2).strip()
    fields = {}
    for line in frontmatter.strip().splitlines():
        key, _, val = line.partition(":")
        val = val.strip().strip('"').strip("'")
        fields[key.strip()] = val

    # Split rest into instruction / cached sections.
    parts = re.split(r"^--- (diff|result) ---$", rest, flags=re.MULTILINE)
    instruction = parts[0].strip()

    cached_diff = None
    cached_result = None
    for i in range(1, len(parts) - 1, 2):
        if parts[i] == "diff":
            cached_diff = parts[i + 1].strip()
        elif parts[i] == "result":
            cached_result = parts[i + 1].strip()

    if not fields.get("block_id") or not instruction:
        return None

    return {
        "chapter": fields.get("chapter", ""),
        "block_id": fields.get("block_id", ""),
        "anchor": fields.get("anchor", ""),
        "window_hash": fields.get("window_hash", ""),
        "instruction": instruction,
        "cached_diff": cached_diff,
        "cached_result": cached_result,
        "source_file": str(path),
    }


def save_cached_fix(ann, window_hash, diff_text, result_html):
    """Rewrite annotation file with cached diff and result."""
    path = Path(ann["source_file"])
    text = path.read_text()
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
    if not m:
        return
    frontmatter = m.group(1)

    # Update or add window_hash in frontmatter.
    if re.search(r"^window_hash:", frontmatter, re.MULTILINE):
        frontmatter = re.sub(
            r"^window_hash:.*$", f"window_hash: {window_hash}",
            frontmatter, flags=re.MULTILINE)
    else:
        frontmatter += f"\nwindow_hash: {window_hash}"

    out = (
        f"---\n{frontmatter}\n---\n\n"
        f"{ann['instruction']}\n\n"
        f"--- diff ---\n{diff_text}\n"
        f"--- result ---\n{result_html}\n"
    )
    path.write_text(out)


def load_annotations(slug):
    """Load all annotations for a given book slug."""
    edits_dir = Path("outputs") / slug / "edits"
    if not edits_dir.is_dir():
        return []
    annotations = []
    for md_file in sorted(edits_dir.glob("*.md")):
        ann = parse_annotation(md_file)
        if ann:
            annotations.append(ann)
    return annotations


# ---------------------------------------------------------------------------
# Element lookup
# ---------------------------------------------------------------------------

def _extract_element(content, match):
    """Given a regex match on an opening tag, extract the full element HTML."""
    tag = match.group(1)
    start = match.start()

    if content[match.end() - 2:match.end()] == "/>":
        return content[start:match.end()]

    depth = 1
    pos = match.end()
    open_re = re.compile(rf"<{tag}[\s>]")
    close_re = re.compile(rf"</{tag}>")
    while depth > 0 and pos < len(content):
        next_open = open_re.search(content, pos)
        next_close = close_re.search(content, pos)
        if not next_close:
            break
        if next_open and next_open.start() < next_close.start():
            depth += 1
            pos = next_open.end()
        else:
            depth -= 1
            if depth == 0:
                return content[start:next_close.end()]
            pos = next_close.end()
    return None


def _all_block_elements(content):
    """Extract all block elements (with data-block-id) from chapter content.

    Returns list of (block_id, element_html, start_pos, end_pos).
    """
    pattern = re.compile(
        r'<(\w+)\s[^>]*data-block-id="([^"]*)"[^>]*>',
        re.DOTALL,
    )
    results = []
    for m in pattern.finditer(content):
        html = _extract_element(content, m)
        if html:
            results.append((m.group(2), html, m.start(), m.start() + len(html)))
    return results


CONTEXT_BLOCKS = 5  # blocks before/after the target to include in the replacement window


def find_block_window(content, block_id, context=CONTEXT_BLOCKS):
    """Find the target block and a window of surrounding blocks.

    Returns (target_html, window_html, window_start, window_end) where
    window_html is the raw substring of content spanning `context` blocks
    before and after the target. edit.py replaces this entire substring
    with Claude's output.

    Returns (None, None, None, None) if block not found.
    """
    elements = _all_block_elements(content)
    target_idx = None
    for i, (bid, _html, _s, _e) in enumerate(elements):
        if bid == block_id:
            target_idx = i
            break

    if target_idx is None:
        return None, None, None, None

    start_idx = max(target_idx - context, 0)
    end_idx = min(target_idx + context + 1, len(elements))
    window_start = elements[start_idx][2]
    window_end = elements[end_idx - 1][3]
    window_html = content[window_start:window_end]
    target_html = elements[target_idx][1]

    return target_html, window_html, window_start, window_end


def find_element_by_anchor(content, anchor):
    """Fuzzy-match anchor text against block elements.

    Returns (block_id, ratio) or (None, 0).
    """
    if not anchor:
        return None, 0

    best_ratio = 0
    best_id = None
    for bid, html, _s, _e in _all_block_elements(content):
        text = re.sub(r"<[^>]+>", "", html).strip()
        ratio = difflib.SequenceMatcher(None, anchor, text[:len(anchor) + 20]).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_id = bid

    return best_id, best_ratio


# ---------------------------------------------------------------------------
# Claude fix
# ---------------------------------------------------------------------------

def write_chapters_to_dir(book, tmpdir):
    """Write all chapter HTML files to a temp directory for Claude to access."""
    for item in book.get_items_of_type(9):  # ITEM_DOCUMENT
        bare = item.file_name.split("/")[-1]
        (Path(tmpdir) / bare).write_bytes(item.get_content())


def apply_fix_with_claude(chapter_dir, chapter_file, block_id,
                          target_html, window_html, instruction):
    """Call local Claude CLI to apply an edit instruction.

    Gives Claude Read/Grep access to all chapter files so it can look up
    any cross-references, footnotes, or other context it needs beyond the
    immediate window.
    """
    prompt = (
        "You are editing HTML blocks from an EPUB. All chapter files are "
        f"available in {chapter_dir}/ — use Read and Grep to look up any "
        "context you need (footnote targets, cross-references, earlier "
        "definitions, content in other chapters, etc.).\n\n"
        f"The block to fix is in {chapter_file}, block id: {block_id}\n\n"
        f"<target>{target_html}</target>\n\n"
        f"<context>\n{window_html}\n</context>\n\n"
        f"Editor's instruction: {instruction}\n\n"
        "Apply the instruction to the blocks in <context>. You may edit, "
        "merge, split, reorder, or delete any of them as needed. If you "
        "need context from other parts of the book, use Read and Grep on "
        f"the files in {chapter_dir}/.\n\n"
        "Preserve data-block-id attributes on blocks you keep unchanged. "
        "Return ONLY the replacement HTML for the entire <context> "
        "section — no explanation, no markdown fences."
    )

    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    proc = subprocess.Popen(
        [
            "claude", "-p",
            "--model", "opus",
            "--no-session-persistence",
            "--verbose",
            "--output-format", "stream-json",
            "--allowedTools", "Read,Grep,Glob",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )

    proc.stdin.write(prompt)
    proc.stdin.close()

    result_text = _stream_claude_output(proc.stdout)

    proc.wait(timeout=300)
    if proc.returncode != 0:
        stderr = proc.stderr.read()
        return None, f"Claude CLI failed (rc={proc.returncode}): {stderr}"

    output = result_text.strip()
    # Strip markdown fences if present
    m = re.search(r"```(?:html)?\s*(.*?)\s*```", output, re.DOTALL)
    if m:
        output = m.group(1)

    # Strip any non-HTML preamble (reasoning that leaked into the output).
    # The replacement HTML always starts with a tag that has data-block-id.
    first_block = re.search(r"<\w+\s[^>]*data-block-id=", output)
    if first_block and first_block.start() > 0:
        output = output[first_block.start():]

    return output, None


def _stream_claude_output(stdout):
    """Read streaming JSON from Claude CLI, print progress, return final result.

    Streams thinking (dim) and tool-use events to the terminal. Text
    output (the HTML result) is not printed — only the final result from
    the 'result' event is returned.
    """
    result_text = ""
    t_start = time.monotonic()
    t_first_event = None
    num_turns = 0

    for line in stdout:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        if t_first_event is None:
            t_first_event = time.monotonic()

        etype = event.get("type")

        if etype == "assistant":
            num_turns += 1
            for block in event.get("message", {}).get("content", []):
                btype = block.get("type")
                if btype == "tool_use":
                    tool = block.get("name", "?")
                    tool_input = block.get("input", {})
                    summary = _tool_summary(tool, tool_input)
                    sys.stdout.write(f"    {_BLUE}[{tool}: {summary}]{_RESET}\n")
                    sys.stdout.flush()

        elif etype == "result":
            result_text = event.get("result", "")
            duration = event.get("duration_ms", 0)
            api_ms = event.get("duration_api_ms", 0)
            cost = event.get("total_cost_usd", 0)
            t_total = time.monotonic() - t_start
            t_startup = (t_first_event - t_start) if t_first_event else 0
            print(
                f"    {_DIM}⏱  total={t_total:.1f}s  startup={t_startup:.1f}s  "
                f"api={api_ms/1000:.1f}s  turns={num_turns}  "
                f"cost=${cost:.4f}{_RESET}",
                flush=True,
            )

    return result_text


def _tool_summary(tool, tool_input):
    """One-line summary of a tool call for display."""
    if tool == "Read":
        return tool_input.get("file_path", "?")
    if tool == "Grep":
        pattern = tool_input.get("pattern", "?")
        path = tool_input.get("path", "")
        return f"/{pattern}/ in {path}" if path else f"/{pattern}/"
    if tool == "Glob":
        return tool_input.get("pattern", "?")
    return json.dumps(tool_input, ensure_ascii=False)[:80]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _word_diff_line(old, new):
    """Produce a single line showing word-level changes between old and new.

    Unchanged words are dim, deletions are red+strikethrough, additions
    are green+bold.  Uses SequenceMatcher on word-level tokens.
    """
    STRIKE = "\033[9m"
    old_words = re.findall(r"\S+|\s+", old)
    new_words = re.findall(r"\S+|\s+", new)
    sm = difflib.SequenceMatcher(None, old_words, new_words)
    parts = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            parts.append(f"{_BASE01}{''.join(old_words[i1:i2])}{_RESET}")
        elif tag == "replace":
            parts.append(f"{_RED}{STRIKE}{''.join(old_words[i1:i2])}{_RESET}")
            parts.append(f"{_GREEN}{_BOLD}{''.join(new_words[j1:j2])}{_RESET}")
        elif tag == "delete":
            parts.append(f"{_RED}{STRIKE}{''.join(old_words[i1:i2])}{_RESET}")
        elif tag == "insert":
            parts.append(f"{_GREEN}{_BOLD}{''.join(new_words[j1:j2])}{_RESET}")
    return "".join(parts)


def _print_diff(window_html, fixed_html):
    """Print a word-level diff between window and fixed HTML.

    Groups consecutive changed lines, shows word-level highlighting
    for replaced lines, and omits large unchanged regions.
    Returns the unified diff text for caching in the annotation file.
    """
    old_lines = window_html.splitlines()
    new_lines = fixed_html.splitlines()
    sm = difflib.SequenceMatcher(None, old_lines, new_lines)
    output = []

    print()
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            # Show at most 1 context line at each boundary.
            lines = old_lines[i1:i2]
            if len(lines) <= 2:
                for ln in lines:
                    print(f"  {_BASE01}{ln}{_RESET}")
            else:
                print(f"  {_BASE01}{lines[0]}{_RESET}")
                print(f"  {_DIM}  … {len(lines) - 2} unchanged lines …{_RESET}")
                print(f"  {_BASE01}{lines[-1]}{_RESET}")
        elif tag == "replace":
            # Word-level diff for each pair of old/new lines.
            old_chunk = old_lines[i1:i2]
            new_chunk = new_lines[j1:j2]
            pairs = max(len(old_chunk), len(new_chunk))
            for k in range(pairs):
                old = old_chunk[k] if k < len(old_chunk) else ""
                new = new_chunk[k] if k < len(new_chunk) else ""
                if old and new:
                    print(f"  {_word_diff_line(old, new)}")
                elif old:
                    print(f"  {_RED}{old}{_RESET}")
                else:
                    print(f"  {_GREEN}{_BOLD}{new}{_RESET}")
        elif tag == "delete":
            for ln in old_lines[i1:i2]:
                print(f"  {_RED}{ln}{_RESET}")
        elif tag == "insert":
            for ln in new_lines[j1:j2]:
                print(f"  {_GREEN}{_BOLD}{ln}{_RESET}")

    # Build plain unified diff text for the cache file.
    udiff = difflib.unified_diff(
        window_html.splitlines(keepends=True),
        fixed_html.splitlines(keepends=True),
        fromfile="before", tofile="after", n=1)
    return "".join(udiff)


def main():
    ap = argparse.ArgumentParser(
        description="Apply annotation fixes to EPUB",
        usage="%(prog)s inputs/<name> [--force]",
    )
    ap.add_argument("input", help="Input directory (e.g. inputs/shattered)")
    ap.add_argument("--force", action="store_true",
                    help="Ignore cached diffs and re-evaluate through the LLM")
    args = ap.parse_args()

    input_dir = Path(args.input)
    slug = input_dir.name
    epub_path = Path("outputs") / slug / f"{slug}-unedited.epub"
    if not epub_path.exists():
        sys.exit(f"EPUB not found: {epub_path}\n  Run: python convert.py {input_dir}")
    annotations = load_annotations(slug)
    if not annotations:
        print(f"No annotations found in outputs/{slug}/edits/")
        return

    print(f"Loaded {len(annotations)} annotation(s) for '{slug}'")

    book = epub.read_epub(str(epub_path))

    # Index chapters by filename
    chapter_map = {}
    for item in book.get_items_of_type(9):  # ITEM_DOCUMENT
        chapter_map[item.file_name] = item
        bare = item.file_name.split("/")[-1]
        if bare != item.file_name:
            chapter_map[bare] = item

    # Chapter dir for Claude tool access — created lazily on first cache miss.
    chapter_dir = None

    applied = 0
    skipped = []

    for ann in annotations:
        chapter_file = ann["chapter"]
        item = chapter_map.get(chapter_file)
        if not item:
            item = chapter_map.get(f"EPUB/{chapter_file}")
        if not item:
            skipped.append((ann["source_file"], f"chapter not found: {chapter_file}"))
            continue

        content = item.get_content().decode("utf-8")

        # Primary: lookup by block_id
        block_id = ann["block_id"]
        target_html, window_html, win_start, win_end = find_block_window(
            content, block_id)
        lookup_method = "block_id"

        # Fallback: anchor text
        if not target_html and ann["anchor"]:
            fallback_id, ratio = find_element_by_anchor(content, ann["anchor"])
            lookup_method = f"anchor (ratio={ratio:.2f})"
            if ratio < 0.6:
                skipped.append((
                    ann["source_file"],
                    f"anchor match too weak ({ratio:.2f}): {ann['anchor'][:40]}...",
                ))
                continue
            if fallback_id:
                target_html, window_html, win_start, win_end = find_block_window(
                    content, fallback_id)

        if not target_html:
            skipped.append((ann["source_file"], "element not found"))
            continue

        w = _cols()
        print(f"\n\n{_DIM}{'━' * w}{_RESET}")
        print(f"  {_BOLD}Fixing{_RESET} {ann['source_file']} {_DIM}(via {lookup_method}){_RESET}")
        print(f"    {_YELLOW}Block:{_RESET} {block_id}")
        print(f"    {_YELLOW}Instruction:{_RESET} {ann['instruction']}")

        # Try cached result first.
        cur_hash = _window_hash(window_html)
        if (not args.force
                and ann.get("cached_result")
                and ann.get("window_hash") == cur_hash):
            fixed_html = ann["cached_result"]
            print(f"    {_DIM}(cached){_RESET}")
            _print_diff(window_html, fixed_html)
            content = content[:win_start] + fixed_html + content[win_end:]
            item.set_content(content.encode("utf-8"))
            applied += 1
            continue

        # Cache miss — call the LLM.
        if chapter_dir is None:
            chapter_dir = tempfile.mkdtemp(prefix="epub-chapters-")
            write_chapters_to_dir(book, chapter_dir)

        fixed_html, err = apply_fix_with_claude(
            chapter_dir, chapter_file, block_id,
            target_html, window_html, ann["instruction"])

        if err:
            skipped.append((ann["source_file"], err))
            continue

        diff_text = _print_diff(window_html, fixed_html)

        # Cache the result back into the annotation file.
        save_cached_fix(ann, cur_hash, diff_text, fixed_html)

        content = content[:win_start] + fixed_html + content[win_end:]
        item.set_content(content.encode("utf-8"))
        applied += 1

    # Write output
    out_path = epub_path.with_name(f"{slug}.epub")

    # Fix TOC entries with missing uid (ebooklib round-trip bug).
    for i, entry in enumerate(book.toc):
        if isinstance(entry, epub.Link) and entry.uid is None:
            entry.uid = f"toc-{i}"
        elif isinstance(entry, tuple) and len(entry) == 2:
            section, children = entry
            if isinstance(section, epub.Link) and section.uid is None:
                section.uid = f"toc-section-{i}"
            for j, child in enumerate(children):
                if isinstance(child, epub.Link) and child.uid is None:
                    child.uid = f"toc-{i}-{j}"

    epub.write_epub(str(out_path), book, {})

    w = _cols()
    print(f"\n{_DIM}{'━' * w}{_RESET}")
    print(f"  {_BOLD}Summary{_RESET}")
    print(f"    {_GREEN}Applied:{_RESET} {applied}")
    print(f"    {_RED}Skipped:{_RESET} {len(skipped)}")
    for filename, reason in skipped:
        print(f"      {_DIM}{filename}: {reason}{_RESET}")
    print(f"    {_YELLOW}Output:{_RESET} {out_path}")


if __name__ == "__main__":
    main()
