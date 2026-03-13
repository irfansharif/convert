# convert

PDF-to-EPUB converter using [Marker](https://github.com/VikParuchuri/marker) OCR and [Qwen2.5-VL](https://huggingface.co/Qwen/Qwen2.5-VL-7B-Instruct) running on [Modal](https://modal.com) GPUs. Includes a side-by-side viewer for manual annotation and a [Claude](https://claude.com/claude-code)-powered fix-up pipeline to apply corrections.

![Image](https://github.com/user-attachments/assets/c890ba45-f397-4da4-9b9c-9eba45a71cd9)
![Image](https://github.com/user-attachments/assets/817a2226-8c89-40a0-8069-72e84ccab80e)

## Prerequisites

- Python 3.10+
- A [Modal](https://modal.com) account with `modal` CLI configured
- [Claude Code](https://claude.com/claude-code) CLI installed (used for TOC refinement and the fix-up pipeline)
- `pip install -r requirements.txt`

## Usage

1. Place your PDF in a directory under `inputs/`:

   ```
   inputs/<name>/<name>.pdf
   ```

   Optionally add a `metadata.md` with YAML frontmatter for title, author, and cover image:

   ```yaml
   ---
   title: "Book Title"
   author: "Author Name"
   cover: image.webp
   ---
   ```

   The cover path is relative to the input directory.

2. Deploy the Modal apps (first time only):

   ```
   modal deploy modal/app.py
   modal deploy modal/llm.py
   ```

   `modal/app.py` runs Marker+Surya OCR on an H100. `modal/llm.py` serves Qwen2.5-VL-7B-Instruct via vLLM on an A10G for vision-language tasks during conversion.

3. Run the converter. This OCRs the PDF on Modal, does some post-processing via Claude, builds an EPUB, and writes it to `outputs/<name>/`.

   ```
   python convert.py inputs/<name>

   # Additional flags:
   # --json runs only the OCR + LLM pass, saving raw JSON (no EPUB stitching)
   # --from-json stitches together the EPUB from saved JSON
   # --edit works through annotations emitted by the viewer using Claude
   ```

   Output files:

   ```
   outputs/<name>/data.json              # raw Marker JSON
   outputs/<name>/blocks.json            # block-to-page mapping (for viewer)
   outputs/<name>/<name>-unedited.epub   # initial EPUB before any fixes
   outputs/<name>/<name>.epub            # final EPUB after fixes
   ```

## Editing

After conversion, review and edit the EPUB output using the viewer and fix-up pipeline.

1. Launch the viewer to compare the EPUB against the source PDF side-by-side:

   ```
   python viewer.py inputs/<name>
   open http://127.0.0.1:8081
   ```

2. Annotate blocks in the viewer UI. Annotations are saved as markdown files under `outputs/<name>/edits/`, each targeting a single HTML block by ID with a free-text editing instruction.

3. Run the fix-up pipeline to apply all annotations:

   ```
   python edit.py inputs/<name>
   ```

   This sends each annotation and its matching HTML element to Claude (opus) for rewriting, and produces the final `outputs/<name>/<name>.epub`. Results are cached in the annotation files to avoid redundant LLM calls.

   ```
   python edit.py inputs/<name> --force     # Re-run all (ignore cache)
   ```
