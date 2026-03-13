#!/usr/bin/env python3
"""Side-by-side PDF/EPUB viewer with annotation support.

Usage:
    python viewer.py inputs/shattered
    open http://127.0.0.1:8081

Infers outputs/shattered/shattered-unedited.epub (and shattered.epub if present) from the input directory.
"""

import argparse
import json
import re
import sys
import zipfile
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path


# ---------------------------------------------------------------------------
# EPUB extraction helpers
# ---------------------------------------------------------------------------

def load_epub(epub_path):
    """Extract chapter list, content, styles, and images from an EPUB."""
    zf = zipfile.ZipFile(epub_path)
    names = zf.namelist()

    # Find OPF file from container.xml
    chapters = []
    styles = {}
    images = {}

    # Collect all files by type
    for name in names:
        lower = name.lower()
        if lower.endswith((".xhtml", ".html", ".htm")) and "nav" not in lower:
            content = zf.read(name).decode("utf-8", errors="replace")
            title = ""
            m = re.search(r"<h[12][^>]*>(.*?)</h[12]>", content, re.DOTALL)
            if m:
                title = re.sub(r"<[^>]+>", "", m.group(1)).strip()
            chapters.append({
                "filename": name.split("/")[-1],
                "full_path": name,
                "title": title,
                "content": content,
            })
        elif lower.endswith(".css"):
            styles[name.split("/")[-1]] = zf.read(name).decode("utf-8", errors="replace")
        elif lower.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")):
            images[name] = zf.read(name)

    # Sort chapters by filename
    chapters.sort(key=lambda c: c["filename"])
    zf.close()
    return chapters, styles, images


def load_block_map(epub_path):
    """Load block_map.json from the same directory as the EPUB."""
    map_path = Path(epub_path).parent / "blocks.json"
    if map_path.exists():
        return json.loads(map_path.read_text())
    return {}


def load_page_sizes(epub_path):
    """Extract page dimensions from data.json (Marker output)."""
    data_path = Path(epub_path).parent / "data.json"
    if not data_path.exists():
        return {}
    data = json.loads(data_path.read_text())
    sizes = {}
    for child in data.get("children", []):
        m = re.search(r"/page/(\d+)", child.get("id", ""))
        if not m:
            continue
        bbox = child.get("bbox")
        if bbox and len(bbox) == 4:
            page_num = int(m.group(1))
            sizes[page_num] = {
                "width": bbox[2] - bbox[0], "height": bbox[3] - bbox[1],
                "x0": bbox[0], "y0": bbox[1],
            }
    return sizes


# ---------------------------------------------------------------------------
# HTML frontend
# ---------------------------------------------------------------------------

HTML = """\
<!DOCTYPE html>
<html>
<head>
<title>Edit Studio</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600&family=Newsreader:ital,wght@0,400;0,500;1,400&display=swap" rel="stylesheet">
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: 'Inter', system-ui, -apple-system, sans-serif; background: #FFFFFF; color: #1E3322; height: 100vh; display: flex; flex-direction: column; }
html { zoom: 2; }

.toolbar {
    background: #1E3322; padding: 0 2rem; display: flex; align-items: center; justify-content: space-between;
    height: 56px; flex-shrink: 0;
}
.toolbar-left { display: flex; align-items: center; gap: 24px; height: 100%; }
.toolbar-right { display: flex; align-items: center; gap: 8px; height: 100%; }
.toolbar-right .page-icon { color: #FFFFFF; font-size: 0; line-height: 0; display: flex; align-items: center; }
.toolbar-right .page-icon svg { width: 16px; height: 16px; }
.toolbar .info {
    font-family: 'Inter', system-ui, -apple-system, sans-serif;
    font-size: 14px; font-weight: 300; color: #FFFFFF; white-space: nowrap;
    -webkit-font-smoothing: antialiased;
    font-variant-numeric: tabular-nums;
}
.toolbar-btn {
    background: rgba(255,255,255,0.08); color: #FFFFFF; border: none; border-radius: 20px;
    padding: 6px 12px; font-size: 13px; font-weight: 400;
    font-family: 'Inter', system-ui, -apple-system, sans-serif;
    cursor: pointer; transition: background 0.15s; display: flex; align-items: center; gap: 6px;
    -webkit-font-smoothing: antialiased;
}
.toolbar-btn:hover { background: rgba(255,255,255,0.15); }
.toolbar-btn svg { width: 14px; height: 14px; }
.toolbar-btn.active { background: rgba(255,255,255,0.2); }

/* Custom dropdown panels */
.toolbar-select-wrap { position: relative; display: flex; align-items: center; }
.toolbar-select-wrap select { display: none; }
.dropdown-panel {
    display: none; position: fixed; z-index: 300;
    width: 280px; background: #FFFFFF;
    border-radius: 10px; border: 1px solid #E2E4E2;
    box-shadow: 0 8px 24px rgba(0,0,0,0.09), 0 2px 6px rgba(0,0,0,0.04);
    overflow: hidden;
    font-family: 'Inter', system-ui, -apple-system, sans-serif;
    flex-direction: column;
}
.dropdown-panel.visible { display: flex; }
.dropdown-header {
    display: flex; justify-content: space-between; align-items: center;
    padding: 14px 18px; background: #1E3322;
}
.dropdown-header span {
    font-size: 13px; font-weight: 600; color: #FFFFFF; letter-spacing: 0.3px;
}
.dropdown-header button {
    background: none; border: none; color: #FFFFFF; cursor: pointer;
    padding: 0; line-height: 0;
}
.dropdown-header button svg { width: 16px; height: 16px; }
.dropdown-list { padding: 6px 0; max-height: 320px; overflow-y: auto; }
.dropdown-item {
    display: flex; justify-content: space-between; align-items: center;
    padding: 10px 18px; cursor: pointer; transition: background 0.1s;
}
.dropdown-item:hover { background: rgba(30,51,34,0.06); }
.dropdown-item.active { background: rgba(30,51,34,0.09); }
.dropdown-item-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
.dropdown-item-num {
    font-size: 12px; font-weight: 500; color: #6B7B6B; flex-shrink: 0;
}
.dropdown-item.active .dropdown-item-num { font-weight: 600; color: #1E3322; }
.dropdown-item-title {
    font-size: 13px; font-weight: normal; color: #1E3322;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.dropdown-item.active .dropdown-item-title { font-weight: 500; }
.dropdown-item-page {
    font-size: 12px; color: #6B7B6B; flex-shrink: 0; margin-left: 12px;
}
.dropdown-item.active .dropdown-item-page { color: #1E3322; }
.dropdown-footer {
    display: flex; justify-content: center; align-items: center;
    padding: 10px 18px; background: #F4F5F5;
    border-top: 1px solid #E2E4E2;
    font-size: 11px; color: #6B7B6B;
}

.panes { display: flex; flex: 1; overflow: hidden; position: relative; }

#loading-overlay {
    position: absolute; inset: 0; z-index: 200;
    background: #FFFFFF; display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 1rem;
}
#loading-overlay.hidden { display: none; }
.loading-spinner {
    width: 28px; height: 28px; border: 3px solid #E2E4E2;
    border-top-color: #1E3322; border-radius: 50%;
    animation: spin 0.8s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }
.loading-text { color: #6B7B6B; font-size: 0.8rem; letter-spacing: 0.04em; }

.panes.loading .pane { pointer-events: none; }

.pane-col { flex: 1; display: flex; flex-direction: column; overflow: hidden; min-width: 0; }
.pane-label {
    flex-shrink: 0;
    background: #F4F5F5; color: #6B7B6B; text-align: center;
    height: 36px; line-height: 36px;
    font-family: 'Inter', system-ui, -apple-system, sans-serif;
    font-size: 12px; font-weight: 500;
    letter-spacing: 0.03em;
    border-bottom: 1px solid #E2E4E2;
}
.pane { flex: 1; overflow-y: auto; position: relative; }
.pane-pdf { background: #E8EAE8; }
.pane-epub { background: #E8EAE8; color: #1E3322; }
.pane-fixed { }
.pane-divider {
    width: 0; flex-shrink: 0; position: relative;
}
.flow-arrow {
    position: absolute; top: 6px; left: -12px; z-index: 60;
    width: 24px; height: 24px; border-radius: 12px;
    background: #F4F5F5; display: flex; align-items: center; justify-content: center;
}
.flow-arrow svg { width: 14px; height: 14px; color: #6B7B6B; }

.chapter-section {
    max-width: 480px; margin: 1rem auto; padding: 2rem 2.5rem;
    background: #FFFFFF;
    box-shadow: 0 2px 12px rgba(0,0,0,0.08), 0 0 1px rgba(0,0,0,0.04);
    border-radius: 2px;
    font-family: 'Newsreader', 'Iowan Old Style', 'Palatino Linotype', Palatino, Georgia, serif;
    font-size: 0.8125rem; line-height: 1.65; color: #6B7B6B;
    text-rendering: optimizeLegibility;
    -webkit-font-smoothing: antialiased;
}
.chapter-section img { max-width: 100%; height: auto; display: block; }
.chapter-section h1, .chapter-section h2, .chapter-section h3 {
    font-family: 'Newsreader', 'Iowan Old Style', 'Palatino Linotype', Palatino, Georgia, serif;
    text-align: left; margin-top: 1.5em; margin-bottom: 0.8em;
    line-height: 1.3; letter-spacing: 0.06em; color: #1E3322;
}
.chapter-section h2 { font-size: 1.125rem; font-weight: 500; }
.chapter-section h3 { font-size: 1rem; font-weight: 500; font-style: italic; }
.chapter-section p {
    text-indent: 0; margin: 0 0 1.25em 0;
    text-align: left; hyphens: none;
}
.chapter-section p:first-of-type { text-indent: 0; }
.chapter-section blockquote {
    margin: 1.2em 2em; font-style: italic; color: #6B7B6B;
    border-left: 2px solid #E2E4E2; padding-left: 1em;
}
.chapter-section .footnote {
    font-size: 0.85em; color: #6B7B6B; margin-top: 2em;
    border-top: 1px solid #E2E4E2; padding-top: 0.8em;
}
.chapter-section table { font-size: 0.9em; }
.chapter-divider {
    border: none; max-width: 480px; margin: 0 auto;
    height: 1rem;
}

.pane-epub [data-block-id] { cursor: pointer; border: 1.5px solid transparent; border-radius: 2px; padding: 2px 4px; transition: border-color 0.15s, background 0.15s; }
.pane-epub [data-block-id]:hover { border-color: rgba(30,51,34,0.2); background: rgba(30,51,34,0.03); }
.pane-epub [data-block-id].selected { border-color: rgba(30,51,34,1); background: rgba(30,51,34,0.06); position: relative; }
.ann-add-btn {
    display: none; position: absolute; bottom: -10px; right: -10px;
    width: 20px; height: 20px; border-radius: 10px;
    background: #1E3322; color: #FFFFFF; border: none;
    font-family: 'Inter', system-ui, sans-serif;
    font-size: 14px; font-weight: 400; line-height: 20px; text-align: center;
    cursor: pointer; z-index: 10; padding: 0;
}
.ann-add-btn:hover { background: #2D6B3F; }
.pane-epub [data-block-id].selected .ann-add-btn { display: block; }
.pane-epub [data-block-id].annotated { position: relative; }
.pane-epub [data-block-id].annotated::after {
    content: '';
    position: absolute; top: -4px; right: -4px;
    background: #E85D45;
    width: 8px; height: 8px; border-radius: 50%;
}

.annotation-panel {
    position: absolute;
    background: #FDFCFA; color: #1E3322;
    border: 1px solid rgba(30,51,34,0.25);
    box-shadow: 0 4px 12px rgba(0,0,0,0.06);
    padding: 0; display: none; z-index: 100;
    font-family: 'Inter', system-ui, -apple-system, sans-serif;
}
.annotation-panel.visible { display: block; }
.annotation-panel .ann-header {
    display: flex; justify-content: space-between; align-items: center;
    padding: 8px 12px;
    border-bottom: 1px solid rgba(30,51,34,0.19);
}
.annotation-panel .ann-header strong { font-size: 11px; font-weight: 600; color: #1E3322; }
.annotation-panel .ann-header span { font-size: 11px; color: #6B7B6B; }
.annotation-panel .ann-body { padding: 12px; display: flex; flex-direction: column; gap: 8px; }
.annotation-panel textarea {
    width: 100%; min-height: 60px; background: #FFFFFF; color: #1E3322;
    border: 1px solid rgba(30,51,34,0.13); border-radius: 0; padding: 8px 10px;
    font-family: 'Inter', system-ui, -apple-system, sans-serif;
    font-size: 11px; line-height: 1.5; resize: vertical;
    transition: border-color 0.15s;
}
.annotation-panel textarea:focus { outline: none; border-color: rgba(30,51,34,0.4); }
.annotation-panel .btn-row { display: flex; justify-content: flex-end; align-items: center; gap: 8px; }
.annotation-panel button {
    border: none; cursor: pointer;
    font-family: 'Inter', system-ui, -apple-system, sans-serif; transition: all 0.15s;
}
.annotation-panel .btn-save {
    background: #1E3322; color: #FFFFFF; border-radius: 3px;
    padding: 6px 14px; font-size: 11px; font-weight: 600;
}
.annotation-panel .btn-save:hover { background: #2D6B3F; }
.annotation-panel .btn-cancel {
    background: #FFFFFF; color: #6B7B6B; border-radius: 3px;
    padding: 6px 14px; font-size: 11px; font-weight: 500;
    border: 1px solid #E2E4E2;
}
.annotation-panel .btn-cancel:hover { background: #F4F5F5; }
.annotation-panel .btn-delete {
    background: none; color: #E85D45; padding: 0; line-height: 0;
}
.annotation-panel .btn-delete svg { width: 16px; height: 16px; }
.annotation-panel .btn-delete:hover { color: #d04a35; }

#pdf-container { padding: 1rem; display: flex; flex-direction: column; align-items: center; gap: 1rem; }
#pdf-container canvas { box-shadow: 0 2px 12px rgba(0,0,0,0.08), 0 0 1px rgba(0,0,0,0.04); cursor: pointer; border-radius: 2px; }
.pdf-page-wrapper { position: relative; display: inline-block; }
.pdf-highlight-overlay {
    position: absolute; background: rgba(30,51,34,0.06);
    border: 1.5px solid rgba(30,51,34,1); border-radius: 2px;
    pointer-events: none;
}
</style>
</head>
<body>

<div class="toolbar">
    <div class="toolbar-left">
        <div class="toolbar-select-wrap">
            <button class="toolbar-btn" id="contents-btn">Contents <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg></button>
            <select id="chapter-select"></select>
        </div>
        <div class="toolbar-select-wrap">
            <button class="toolbar-btn" id="annotations-btn">Annotations <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg></button>
            <select id="ann-select"><option value="">Annotations (0)</option></select>
        </div>
    </div>
    <div class="toolbar-right">
        <span class="page-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/><path d="M10 9H8"/><path d="M16 13H8"/><path d="M16 17H8"/></svg></span>
        <span class="info" id="info"></span>
    </div>
</div>

<div class="dropdown-panel" id="contents-dropdown">
    <div class="dropdown-header">
        <span>Table of Contents</span>
        <button onclick="closeDropdown('contents-dropdown')"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg></button>
    </div>
    <div class="dropdown-list" id="contents-list"></div>
    <div class="dropdown-footer" id="contents-footer"></div>
</div>
<div class="dropdown-panel" id="annotations-dropdown">
    <div class="dropdown-header">
        <span>Annotations</span>
        <button onclick="closeDropdown('annotations-dropdown')"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg></button>
    </div>
    <div class="dropdown-list" id="annotations-list"></div>
    <div class="dropdown-footer" id="annotations-footer"></div>
</div>

<div class="panes loading">
    <div id="loading-overlay">
        <div class="loading-spinner"></div>
        <div class="loading-text">Loading...</div>
    </div>
    <div class="pane-col" id="pdf-col">
        <div class="pane-label">Source</div>
        <div class="pane pane-pdf" id="pdf-pane">
            <div id="pdf-container"></div>
        </div>
    </div>
    <div class="pane-divider"><div class="flow-arrow"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg></div></div>
    <div class="pane-col" id="epub-col">
        <div class="pane-label" id="epub-pane-label">Converted</div>
        <div class="pane pane-epub" id="epub-pane">
            <div class="annotation-panel" id="annotation-panel">
                <div class="ann-header">
                    <strong id="ann-title">Annotation</strong>
                </div>
                <div class="ann-body">
                    <textarea id="ann-instruction" placeholder="Describe the fix needed..."></textarea>
                    <input type="hidden" id="ann-chapter">
                    <input type="hidden" id="ann-block-id">
                    <input type="hidden" id="ann-anchor">
                    <span id="ann-status" style="font-size:11px; color:#E85D45;"></span>
                    <div class="btn-row">
                        <button class="btn-delete" id="ann-delete-btn" onclick="deleteAnnotation()" style="display:none;"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/><line x1="10" x2="10" y1="11" y2="17"/><line x1="14" x2="14" y1="11" y2="17"/></svg></button>
                        <button class="btn-save" onclick="saveAnnotation()">Save</button>
                        <button class="btn-cancel" onclick="closePanel()">Cancel</button>
                    </div>
                </div>
            </div>
        </div>
    </div>
    <div class="pane-divider pane-divider-fixed" style="display:none;"><div class="flow-arrow"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg></div></div>
    <div class="pane-col pane-col-fixed" id="fixed-col" style="display:none;">
        <div class="pane pane-epub pane-fixed" id="fixed-pane"></div>
    </div>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/pdf.js/4.0.379/pdf.min.mjs" type="module"></script>
<script type="module">
import * as pdfjsLib from 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/4.0.379/pdf.min.mjs';
pdfjsLib.GlobalWorkerOptions.workerSrc = 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/4.0.379/pdf.worker.min.mjs';

let pdfDoc = null;
let chapters = [];
let annotations = {};
let blockMap = {};  // block-NNNN → {chapter, page, bbox}
let pageSizes = {}; // 0-indexed page → {width, height} in PDF points
let pageToBlocks = {}; // 1-indexed page → [block-id, ...]
let selectedElement = null;
let hasFixed = false;
const paneZoom = { pdf: 1, epub: 1, fixed: 1 };
const ZOOM_STEP = 0.1;
const ZOOM_MIN = 0.3;
const ZOOM_MAX = 3.0;

// ---- PDF ----

async function loadPdf() {
    try {
        const resp = await fetch('/pdf');
        if (!resp.ok) { document.getElementById('pdf-container').textContent = 'No PDF available'; return; }
        const data = await resp.arrayBuffer();
        pdfDoc = await pdfjsLib.getDocument({data}).promise;
        document.getElementById('info').textContent = 'Page 1 of ' + pdfDoc.numPages;
        await renderAllPdfPages();
    } catch(e) {
        document.getElementById('pdf-container').textContent = 'PDF loading failed: ' + e.message;
    }
}

async function renderAllPdfPages() {
    const container = document.getElementById('pdf-container');
    for (let i = 1; i <= pdfDoc.numPages; i++) {
        const page = await pdfDoc.getPage(i);
        const scale = 1.5;
        const viewport = page.getViewport({scale});
        const wrapper = document.createElement('div');
        wrapper.className = 'pdf-page-wrapper';
        wrapper.setAttribute('data-page', i);
        const canvas = document.createElement('canvas');
        canvas.setAttribute('data-page', i);
        canvas.width = viewport.width;
        canvas.height = viewport.height;
        canvas.addEventListener('click', (e) => {
            onPdfClick(i, e.offsetX, e.offsetY, canvas);
        });
        wrapper.appendChild(canvas);
        container.appendChild(wrapper);
        await page.render({canvasContext: canvas.getContext('2d'), viewport}).promise;
    }
}

// ---- EPUB (continuous scroll) ----

async function loadChaptersIntoPane(paneId, chaptersUrl, chapterUrlPrefix, styleUrl, imgPrefix) {
    const pane = document.getElementById(paneId);
    const resp = await fetch(chaptersUrl);
    if (!resp.ok) return [];
    const chList = await resp.json();

    // Add stylesheet and wait for it to load so layout is stable
    // before we measure element positions for the anchor table.
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = styleUrl;
    await new Promise(resolve => {
        link.onload = resolve;
        link.onerror = resolve;
        document.head.appendChild(link);
    });

    for (let i = 0; i < chList.length; i++) {
        if (i > 0) {
            const hr = document.createElement('hr');
            hr.className = 'chapter-divider';
            pane.appendChild(hr);
        }
        const section = document.createElement('div');
        section.className = 'chapter-section';
        section.id = paneId + '-ch-' + chList[i].filename;
        section.setAttribute('data-chapter', chList[i].filename);
        const r = await fetch(chapterUrlPrefix + encodeURIComponent(chList[i].filename));
        let html = await r.text();
        // Strip <link> stylesheet tags — styles are already loaded via the pane's styleUrl.
        html = html.replace(/<link[^>]*rel=["']stylesheet["'][^>]*>/gi, '');
        // Rewrite image src for the correct prefix.
        // Handle both images/ subdirectory and bare filenames.
        if (imgPrefix) {
            html = html.replace(/src="images\//g, 'src="' + imgPrefix);
            html = html.replace(/src="([^"\/]+\.(png|jpe?g|gif|svg|webp))"/gi,
                'src="' + imgPrefix + '$1"');
        }
        section.innerHTML = html;
        pane.appendChild(section);
    }
    return chList;
}

async function loadAllChapters() {
    chapters = await loadChaptersIntoPane(
        'epub-pane', '/chapters', '/chapter/', '/style.css', '/images/');

    const sel = document.getElementById('chapter-select');
    chapters.forEach((ch) => {
        const opt = document.createElement('option');
        opt.value = ch.filename;
        opt.textContent = (ch.title || ch.filename);
        sel.appendChild(opt);
    });
    sel.addEventListener('change', () => {
        const section = document.getElementById('epub-pane-ch-' + sel.value);
        if (section) section.scrollIntoView({behavior: 'smooth', block: 'start'});
    });

    // Click handlers: highlight block and show + button.
    // The + button opens the annotation panel.
    document.getElementById('epub-pane').querySelectorAll('[data-block-id]').forEach(el => {
        const btn = document.createElement('button');
        btn.className = 'ann-add-btn';
        btn.textContent = '+';
        btn.addEventListener('click', (e) => {
            e.stopPropagation();
            const panel = document.getElementById('annotation-panel');
            if (panel.classList.contains('visible') && selectedElement === el) {
                closePanel();
            } else {
                selectBlock(el);
            }
        });
        el.appendChild(btn);

        el.addEventListener('click', (e) => {
            e.stopPropagation();
            closePanel();
            const blockId = el.getAttribute('data-block-id');
            highlightBlock(blockId, 'both');
            selectedElement = el;
        });
    });

    markAnnotatedBlocks();
}

async function loadFixedChapters() {
    const check = await fetch('/has-fixed');
    const data = await check.json();
    if (!data.has_fixed) return;
    hasFixed = true;

    const fixedCol = document.getElementById('fixed-col');
    fixedCol.style.display = '';
    document.querySelector('.pane-divider-fixed').style.display = '';

    // Add pane label for the fixed pane (into the column, before the pane)
    const fixedLabel = document.createElement('div');
    fixedLabel.className = 'pane-label';
    fixedLabel.textContent = 'Edited';
    const fixedPane = document.getElementById('fixed-pane');
    fixedCol.insertBefore(fixedLabel, fixedPane);

    await loadChaptersIntoPane(
        'fixed-pane', '/fixed/chapters', '/fixed/chapter/', '/fixed/style.css', '/fixed/images/');

    // Click handlers for highlighting only (no annotations)
    fixedPane.querySelectorAll('[data-block-id]').forEach(el => {
        el.addEventListener('click', (e) => {
            e.stopPropagation();
            const blockId = el.getAttribute('data-block-id');
            closePanel();
            highlightBlock(blockId, 'both');
        });
    });
}

// ---- Synchronized scrolling ----

// Which pane the user is actively scrolling (set on pointerenter).
let activePane = null;
// Suppress sync scroll during programmatic scrolling (e.g. highlightBlock).
let suppressSync = false;
// Anchor tables: map each EPUB pane's scroll position to PDF scroll position.
let anchors = [];      // epub-pane ↔ pdf-pane
let fixedAnchors = []; // fixed-pane ↔ pdf-pane

function absoluteTop(el, pane) {
    // Absolute position of el within pane's scrollable area.
    // Account for total accumulated CSS zoom.
    const elRect = el.getBoundingClientRect();
    const paneRect = pane.getBoundingClientRect();
    const z = paneRect.height / pane.offsetHeight;
    return pane.scrollTop + (elRect.top - paneRect.top) / z;
}

function buildAnchorTableForPane(paneId) {
    const pdfPane = document.getElementById('pdf-pane');
    const epubPane = document.getElementById(paneId);
    if (!epubPane) return [];

    const pageOffsets = {};
    const pageHeights = {};
    pdfPane.querySelectorAll('canvas[data-page]').forEach(c => {
        const num = parseInt(c.getAttribute('data-page'));
        pageOffsets[num] = absoluteTop(c, pdfPane);
        pageHeights[num] = c.offsetHeight;
    });

    const result = [];
    const blocks = epubPane.querySelectorAll('[data-block-id]');
    const pageCounts = {};
    const pageIndexes = {};
    blocks.forEach(el => {
        const info = blockMap[el.getAttribute('data-block-id')];
        if (!info || info.page == null || info.page < 0) return;
        const p = info.page + 1;
        pageCounts[p] = (pageCounts[p] || 0) + 1;
        pageIndexes[p] = 0;
    });

    blocks.forEach(el => {
        const bid = el.getAttribute('data-block-id');
        const info = blockMap[bid];
        if (!info || info.page == null || info.page < 0) return;
        const pageNum = info.page + 1;
        if (!pageOffsets[pageNum]) return;

        const epubY = absoluteTop(el, epubPane);
        let pdfY;
        const ps = pageSizes[String(info.page)];
        if (info.bbox && ps && ps.height > 0) {
            // Use exact bbox position within the PDF page.
            const frac = (info.bbox[1] - (ps.y0 || 0)) / ps.height;
            pdfY = pageOffsets[pageNum] + frac * (pageHeights[pageNum] || 0);
        } else {
            // Fallback: distribute evenly across the page.
            const idx = pageIndexes[pageNum] || 0;
            const count = pageCounts[pageNum] || 1;
            const frac = count > 1 ? idx / (count - 1) : 0.5;
            pdfY = pageOffsets[pageNum] + frac * (pageHeights[pageNum] || 0);
        }
        pageIndexes[pageNum] = (pageIndexes[pageNum] || 0) + 1;

        result.push({ epub: epubY, pdf: pdfY });
    });

    // Ensure monotonicity: the interpolation binary search requires both
    // epub and pdf values to be non-decreasing.  Drop any anchor whose pdf
    // value would break the ordering (content reordered vs the PDF).
    const mono = [];
    let maxPdfSoFar = -Infinity;
    for (const a of result) {
        if (a.pdf >= maxPdfSoFar) {
            mono.push(a);
            maxPdfSoFar = a.pdf;
        }
    }
    result.length = 0;
    result.push(...mono);

    if (result.length > 0) {
        // Clamp ends: extrapolate from the first/last real anchor to the
        // scroll boundaries so that the panes stay synced at both extremes.
        // Do NOT force {0,0} — the EPUB may start at a later PDF page.
        const first = result[0];
        const last = result[result.length - 1];
        const maxEpub = epubPane.scrollHeight - epubPane.clientHeight;
        const maxPdf = pdfPane.scrollHeight - pdfPane.clientHeight;
        // Extrapolate backward: maintain the same ratio as the first anchor.
        if (first.epub > 0 || first.pdf > 0) {
            result.unshift({ epub: 0, pdf: Math.max(0, first.pdf - first.epub) });
        }
        // Extrapolate forward: maintain ratio from last anchor.
        if (last.epub < maxEpub || last.pdf < maxPdf) {
            result.push({ epub: maxEpub, pdf: maxPdf });
        }
    }
    return result;
}

function buildAnchorTable() {
    anchors = buildAnchorTableForPane('epub-pane');
    if (hasFixed) fixedAnchors = buildAnchorTableForPane('fixed-pane');
}

function interpolate(anchors, fromKey, toKey, value) {
    // Binary search for the right interval, then linearly interpolate.
    if (anchors.length < 2) return 0;
    if (value <= anchors[0][fromKey]) return anchors[0][toKey];
    if (value >= anchors[anchors.length - 1][fromKey]) return anchors[anchors.length - 1][toKey];

    let lo = 0, hi = anchors.length - 1;
    while (lo < hi - 1) {
        const mid = (lo + hi) >> 1;
        if (anchors[mid][fromKey] <= value) lo = mid;
        else hi = mid;
    }
    const a = anchors[lo], b = anchors[hi];
    const span = b[fromKey] - a[fromKey];
    if (span === 0) return a[toKey];
    const t = (value - a[fromKey]) / span;
    return a[toKey] + t * (b[toKey] - a[toKey]);
}

function setupSyncScroll() {
    const pdfPane = document.getElementById('pdf-pane');
    const epubPane = document.getElementById('epub-pane');
    const fixedPane = document.getElementById('fixed-pane');

    pdfPane.addEventListener('pointerenter', () => { activePane = 'pdf'; });
    pdfPane.addEventListener('pointermove', () => { if (!activePane) activePane = 'pdf'; });
    epubPane.addEventListener('pointerenter', () => { activePane = 'epub'; });
    epubPane.addEventListener('pointermove', () => { if (!activePane) activePane = 'epub'; });
    if (hasFixed) {
        fixedPane.addEventListener('pointerenter', () => { activePane = 'fixed'; });
        fixedPane.addEventListener('pointermove', () => { if (!activePane) activePane = 'fixed'; });
    }

    // Sync all other panes from a given pane's scroll via PDF as the common coordinate.
    function syncFromEpub() {
        if (anchors.length < 2) return;
        const pdfY = interpolate(anchors, 'epub', 'pdf', epubPane.scrollTop);
        pdfPane.scrollTop = pdfY;
        if (hasFixed && fixedAnchors.length >= 2) {
            fixedPane.scrollTop = interpolate(fixedAnchors, 'pdf', 'epub', pdfY);
        }
    }
    function syncFromPdf() {
        if (anchors.length >= 2) {
            epubPane.scrollTop = interpolate(anchors, 'pdf', 'epub', pdfPane.scrollTop);
        }
        if (hasFixed && fixedAnchors.length >= 2) {
            fixedPane.scrollTop = interpolate(fixedAnchors, 'pdf', 'epub', pdfPane.scrollTop);
        }
    }
    function syncFromFixed() {
        if (!hasFixed || fixedAnchors.length < 2) return;
        const pdfY = interpolate(fixedAnchors, 'epub', 'pdf', fixedPane.scrollTop);
        pdfPane.scrollTop = pdfY;
        if (anchors.length >= 2) {
            epubPane.scrollTop = interpolate(anchors, 'pdf', 'epub', pdfY);
        }
    }

    epubPane.addEventListener('scroll', () => {
        if (suppressSync || activePane !== 'epub') return;
        syncFromEpub();
        updateChapterHighlight();
    });
    pdfPane.addEventListener('scroll', () => {
        updateChapterHighlight();
        if (suppressSync || activePane !== 'pdf') return;
        syncFromPdf();
    });
    if (hasFixed) {
        fixedPane.addEventListener('scroll', () => {
            if (suppressSync || activePane !== 'fixed') return;
            syncFromFixed();
            updateChapterHighlight();
        });
    }
}

let chapterHighlightRaf = 0;
function updateChapterHighlight() {
    if (chapterHighlightRaf) return;
    chapterHighlightRaf = requestAnimationFrame(() => {
        chapterHighlightRaf = 0;
        const epubPane = document.getElementById('epub-pane');
        const sel = document.getElementById('chapter-select');
        const paneTop = epubPane.getBoundingClientRect().top;
        let current = null;
        for (const s of epubPane.querySelectorAll('.chapter-section')) {
            if (s.getBoundingClientRect().top - paneTop <= epubPane.clientHeight * 0.3) {
                current = s.getAttribute('data-chapter');
            }
        }
        if (current && sel.value !== current) {
            sel.value = current;
        }
        // Update page indicator from visible PDF page.
        if (pdfDoc) {
            const pdfPane = document.getElementById('pdf-pane');
            const pdfRect = pdfPane.getBoundingClientRect();
            const midY = pdfRect.top + pdfRect.height / 3;
            let visiblePage = 1;
            for (const w of pdfPane.querySelectorAll('.pdf-page-wrapper')) {
                const r = w.getBoundingClientRect();
                if (r.top <= midY && r.bottom > midY) {
                    visiblePage = parseInt(w.getAttribute('data-page'));
                    break;
                }
            }
            document.getElementById('info').textContent = 'Page ' + visiblePage + ' of ' + pdfDoc.numPages;
        }
    });
}

// ---- Annotations ----

function selectBlock(el) {
    const blockId = el.getAttribute('data-block-id');
    highlightBlock(blockId, 'both');
    selectedElement = el;

    const text = el.textContent.trim().substring(0, 60);
    const section = el.closest('.chapter-section');
    const chapter = section ? section.getAttribute('data-chapter') : '';
    const key = chapter + ':' + blockId;
    const existing = annotations[key] || null;

    document.getElementById('ann-chapter').value = chapter;
    document.getElementById('ann-block-id').value = blockId;
    document.getElementById('ann-anchor').value = text;
    document.getElementById('ann-instruction').value = existing ? existing.instruction : '';
    document.getElementById('ann-status').textContent = '';
    const blockNum = blockId.replace(/\D/g, '');
    document.getElementById('ann-title').textContent = existing ? 'Annotation #' + blockNum : 'New annotation';
    document.getElementById('ann-delete-btn').style.display = existing ? '' : 'none';

    const panel = document.getElementById('annotation-panel');
    const epubPane = document.getElementById('epub-pane');
    const elRect = el.getBoundingClientRect();
    const paneRect = epubPane.getBoundingClientRect();
    // Compute total effective zoom (html zoom * pane zoom) by comparing
    // getBoundingClientRect (screen pixels) to offsetHeight (CSS pixels).
    const z = paneRect.height / epubPane.offsetHeight;

    // Match the annotation panel width to the highlighted block's width.
    const elW = elRect.width / z;
    const paneW = epubPane.clientWidth;
    const panelW = Math.min(elW, paneW - 16);

    // Bottom-left of the highlighted block, converted to CSS coordinates.
    const top = (elRect.bottom - paneRect.top) / z + epubPane.scrollTop + 6;
    const elLeft = (elRect.left - paneRect.left) / z;
    const left = Math.min(elLeft, paneW - panelW - 8);
    panel.style.left = Math.max(8, left) + 'px';
    panel.style.top = top + 'px';
    panel.style.width = panelW + 'px';
    panel.classList.add('visible');
    // Delay focus so it doesn't cancel the in-progress smooth scroll,
    // and use preventScroll to avoid the browser scrolling to the panel.
    setTimeout(() => {
        document.getElementById('ann-instruction').focus({preventScroll: true});
    }, 620);
}

// Enter saves annotation, Shift+Enter inserts newline.
document.getElementById('ann-instruction').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        saveAnnotation();
    }
});

function clearHighlights() {
    document.querySelectorAll('.pdf-highlight-overlay').forEach(el => el.remove());
    document.querySelectorAll('[data-block-id].selected').forEach(el => el.classList.remove('selected'));
}

function addPdfOverlay(pageNum, bbox) {
    const wrapper = document.querySelector(`.pdf-page-wrapper[data-page="${pageNum}"]`);
    if (!wrapper) return;
    const canvas = wrapper.querySelector('canvas');
    if (!canvas) return;
    const ps = pageSizes[String(pageNum - 1)];
    if (!ps) return;

    const scaleX = canvas.width / ps.width;
    const scaleY = canvas.height / ps.height;
    const x0 = ps.x0 || 0;
    const y0 = ps.y0 || 0;

    const overlay = document.createElement('div');
    overlay.className = 'pdf-highlight-overlay';
    const pad = 4;
    overlay.style.left = ((bbox[0] - x0) * scaleX - pad) + 'px';
    overlay.style.top = ((bbox[1] - y0) * scaleY - pad) + 'px';
    overlay.style.width = ((bbox[2] - bbox[0]) * scaleX + pad * 2) + 'px';
    overlay.style.height = ((bbox[3] - bbox[1]) * scaleY + pad * 2) + 'px';
    wrapper.appendChild(overlay);
}

function scrollTopToCenter(el, pane) {
    // Scroll pane so the top edge of el is at the vertical center.
    // Account for total accumulated CSS zoom (html zoom * pane zoom).
    const elRect = el.getBoundingClientRect();
    const paneRect = pane.getBoundingClientRect();
    const z = paneRect.height / pane.offsetHeight;
    const elTopInPane = (elRect.top - paneRect.top) / z;
    const target = pane.scrollTop + elTopInPane - pane.clientHeight / 3;
    pane.scrollTo({top: target, behavior: 'smooth'});
}

function scrollPdfToBlock(info) {
    // Scroll the PDF pane so the top of the block's bbox is centered.
    const pdfPane = document.getElementById('pdf-pane');
    const pageNum = info.page + 1;
    const wrapper = document.querySelector(`.pdf-page-wrapper[data-page="${pageNum}"]`);
    if (!wrapper) return;
    if (!info.bbox) {
        scrollTopToCenter(wrapper, pdfPane);
        return;
    }
    const canvas = wrapper.querySelector('canvas');
    const ps = pageSizes[String(pageNum - 1)];
    if (!canvas || !ps) { scrollTopToCenter(wrapper, pdfPane); return; }
    const scaleY = canvas.height / ps.height;
    const bboxTopInCanvas = (info.bbox[1] - (ps.y0 || 0)) * scaleY;
    const wrapperRect = wrapper.getBoundingClientRect();
    const paneRect = pdfPane.getBoundingClientRect();
    const z = paneRect.height / pdfPane.offsetHeight;
    const bboxTopInPane = (wrapperRect.top - paneRect.top) / z + bboxTopInCanvas;
    pdfPane.scrollTo({top: pdfPane.scrollTop + bboxTopInPane - pdfPane.clientHeight / 3, behavior: 'smooth'});
}

function highlightBlock(blockId, scrollTo) {
    // Highlight a block across all panes, including extra bboxes
    // from merged paragraphs that span multiple PDF pages.
    clearHighlights();
    document.querySelectorAll(`[data-block-id="${blockId}"]`).forEach(el => {
        el.classList.add('selected');
    });

    const info = blockMap[blockId];
    const hasPdfPos = info && info.page != null && info.page >= 0;
    if (hasPdfPos) {
        if (info.bbox) addPdfOverlay(info.page + 1, info.bbox);
        for (const extra of (info.extra_bboxes || [])) {
            addPdfOverlay(extra.page + 1, extra.bbox);
        }
    }

    // Scroll panes to center the top of the highlighted content.
    // 'both' = all three panes, 'all-but-fixed' = PDF + original EPUB.
    // Suppress sync scroll so each pane scrolls independently to the
    // correct position without fighting the sync handlers.
    const scrollPdf = ['both', 'all-but-fixed'].includes(scrollTo);
    const scrollEpub = ['both', 'all-but-fixed'].includes(scrollTo);
    const scrollFixed = scrollTo === 'both' && hasFixed;

    suppressSync = true;
    if (scrollPdf && hasPdfPos) {
        scrollPdfToBlock(info);
    }
    if (scrollEpub) {
        const el = document.querySelector(`#epub-pane [data-block-id="${blockId}"]`);
        if (el) scrollTopToCenter(el, document.getElementById('epub-pane'));
    }
    if (scrollFixed) {
        const el = document.querySelector(`#fixed-pane [data-block-id="${blockId}"]`);
        if (el) scrollTopToCenter(el, document.getElementById('fixed-pane'));
    }
    // Re-enable sync after smooth scrolls settle.
    setTimeout(() => { suppressSync = false; }, 600);
}

function onPdfClick(pageNum, canvasX, canvasY, canvas) {
    // Close any open annotation panel and clear previous selection.
    closePanel();

    // Hit-test: convert canvas pixel coords to PDF-point coords.
    const ps = pageSizes[String(pageNum - 1)];
    const bids = pageToBlocks[pageNum] || [];
    if (ps && bids.length > 0) {
        const pdfX = canvasX * (ps.width / canvas.width) + (ps.x0 || 0);
        const pdfY = canvasY * (ps.height / canvas.height) + (ps.y0 || 0);

        // Find the block whose bbox contains the click point.
        // Check the primary bbox and any extra_bboxes (merged paragraphs).
        let hitBid = null;
        let bestDist = Infinity;
        const zeroPage = pageNum - 1;
        for (const bid of bids) {
            const info = blockMap[bid] || {};
            // Collect all bboxes for this block on this page.
            const bboxes = [];
            if (info.bbox && info.page === zeroPage) bboxes.push(info.bbox);
            for (const extra of (info.extra_bboxes || [])) {
                if (extra.page === zeroPage) bboxes.push(extra.bbox);
            }
            for (const bbox of bboxes) {
                if (pdfX >= bbox[0] && pdfX <= bbox[2] && pdfY >= bbox[1] && pdfY <= bbox[3]) {
                    hitBid = bid;
                    break;
                }
                const cx = (bbox[0] + bbox[2]) / 2, cy = (bbox[1] + bbox[3]) / 2;
                const d = (pdfX - cx) ** 2 + (pdfY - cy) ** 2;
                if (d < bestDist) { bestDist = d; hitBid = bid; }
            }
            if (hitBid && bboxes.some(b => pdfX >= b[0] && pdfX <= b[2] && pdfY >= b[1] && pdfY <= b[3])) break;
        }

        if (hitBid) {
            highlightBlock(hitBid, 'both');  // scrolls all panes including PDF
            return;
        }
    }

    // Fallback: no bbox data, highlight all blocks on this page.
    clearHighlights();
    let firstEl = null;
    for (const bid of bids) {
        document.querySelectorAll(`[data-block-id="${bid}"]`).forEach(el => {
            el.classList.add('selected');
            if (!firstEl) firstEl = el;
        });
        const bbox = (blockMap[bid] || {}).bbox;
        if (bbox) addPdfOverlay(pageNum, bbox);
    }
    if (firstEl) {
        scrollTopToCenter(firstEl, document.getElementById('epub-pane'));
        if (hasFixed) {
            const fixedEl = document.querySelector(`#fixed-pane [data-block-id="${firstEl.getAttribute('data-block-id')}"]`);
            if (fixedEl) scrollTopToCenter(fixedEl, document.getElementById('fixed-pane'));
        }
    }
}

window.closePanel = function() {
    document.getElementById('annotation-panel').classList.remove('visible');
    clearHighlights();
    selectedElement = null;
};

window.saveAnnotation = async function() {
    const chapter = document.getElementById('ann-chapter').value;
    const blockId = document.getElementById('ann-block-id').value;
    const anchor = document.getElementById('ann-anchor').value;
    const instruction = document.getElementById('ann-instruction').value.trim();
    if (!instruction) { document.getElementById('ann-status').textContent = 'Instruction required'; return; }

    const resp = await fetch('/annotations', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({chapter, block_id: blockId, anchor, instruction}),
    });
    const result = await resp.json();
    if (result.error) {
        document.getElementById('ann-status').textContent = 'Error: ' + result.error;
    } else {
        await loadAnnotations();
        markAnnotatedBlocks();
        closePanel();
    }
};

window.deleteAnnotation = async function() {
    const chapter = document.getElementById('ann-chapter').value;
    const blockId = document.getElementById('ann-block-id').value;

    const resp = await fetch('/annotations', {
        method: 'DELETE',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({chapter, block_id: blockId}),
    });
    const result = await resp.json();
    if (result.error) {
        document.getElementById('ann-status').textContent = 'Error: ' + result.error;
    } else {
        await loadAnnotations();
        markAnnotatedBlocks();
        closePanel();
    }
};

async function loadAnnotations() {
    const resp = await fetch('/annotations');
    const list = await resp.json();
    annotations = {};
    list.forEach(ann => {
        annotations[ann.chapter + ':' + ann.block_id] = ann;
    });
}

function markAnnotatedBlocks() {
    document.getElementById('epub-pane').querySelectorAll('[data-block-id]').forEach(el => {
        const section = el.closest('.chapter-section');
        const chapter = section ? section.getAttribute('data-chapter') : '';
        const key = chapter + ':' + el.getAttribute('data-block-id');
        if (annotations[key]) {
            el.classList.add('annotated');
        } else {
            el.classList.remove('annotated');
        }
    });
    // Populate the annotation selector dropdown.
    const sel = document.getElementById('ann-select');
    const keys = Object.keys(annotations).sort();
    sel.innerHTML = '';
    const placeholder = document.createElement('option');
    placeholder.value = '';
    placeholder.textContent = `Annotations (${keys.length})`;
    sel.appendChild(placeholder);
    keys.forEach(key => {
        const ann = annotations[key];
        const opt = document.createElement('option');
        opt.value = key;
        const preview = ann.instruction.substring(0, 40) + (ann.instruction.length > 40 ? '...' : '');
        opt.textContent = `${ann.block_id}: ${preview}`;
        sel.appendChild(opt);
    });
}

// ---- Init ----
blockMap = await fetch('/block-map').then(r => r.json());
pageSizes = await fetch('/page-sizes').then(r => r.json());
// Build reverse index: 1-indexed page → [block-id, ...]
for (const [bid, info] of Object.entries(blockMap)) {
    if (info.page == null || info.page < 0) continue;
    const p = info.page + 1;
    (pageToBlocks[p] = pageToBlocks[p] || []).push(bid);
    // Also index extra pages from merged paragraphs.
    for (const extra of (info.extra_bboxes || [])) {
        const ep = extra.page + 1;
        const arr = (pageToBlocks[ep] = pageToBlocks[ep] || []);
        if (!arr.includes(bid)) arr.push(bid);
    }
}
await loadAnnotations();
await loadAllChapters();
await loadFixedChapters();
await loadPdf();
// Wait for fonts and layout to fully settle before measuring positions.
await document.fonts.ready;
// Multiple rAF cycles to ensure reflow from CSS/fonts is fully committed.
for (let i = 0; i < 3; i++) {
    await new Promise(r => requestAnimationFrame(r));
}
// Compute initial per-pane zoom so content has equal left/right margins
// matching the design ratio (content is 95% of pane width, 2.5% margin each side).
const CONTENT_RATIO = 0.95;
function computeInitialZoom(paneId, contentMaxWidth) {
    const pane = document.getElementById(paneId);
    if (!pane) return 1;
    const paneW = pane.clientWidth;
    // We want: contentMaxWidth * zoom = CONTENT_RATIO * paneW
    return (CONTENT_RATIO * paneW) / contentMaxWidth;
}
// EPUB content max-width is 480px (from .chapter-section).
const epubZoom = computeInitialZoom('epub-pane', 480);
paneZoom.epub = epubZoom;
document.getElementById('epub-pane').style.zoom = epubZoom;
if (hasFixed) {
    paneZoom.fixed = epubZoom;
    document.getElementById('fixed-pane').style.zoom = epubZoom;
}
// PDF: use the first canvas width as the content width.
const firstCanvas = document.querySelector('#pdf-container canvas');
if (firstCanvas) {
    const pdfZoom = computeInitialZoom('pdf-pane', firstCanvas.width);
    paneZoom.pdf = pdfZoom;
    document.getElementById('pdf-pane').style.zoom = pdfZoom;
}
buildAnchorTable();
setupSyncScroll();

// Initial sync: align all panes from PDF's starting position.
if (anchors.length >= 2) {
    const pdfPane = document.getElementById('pdf-pane');
    const epubPane = document.getElementById('epub-pane');
    epubPane.scrollTop = interpolate(anchors, 'pdf', 'epub', pdfPane.scrollTop);
    if (hasFixed && fixedAnchors.length >= 2) {
        const fixedPane = document.getElementById('fixed-pane');
        fixedPane.scrollTop = interpolate(fixedAnchors, 'pdf', 'epub', pdfPane.scrollTop);
    }
}

// All loaded and synced — reveal the UI.
document.querySelector('.panes').classList.remove('loading');
document.getElementById('loading-overlay').classList.add('hidden');

// Annotation selector: jump to annotated block.
document.getElementById('ann-select').addEventListener('change', (e) => {
    const key = e.target.value;
    if (!key) return;
    const ann = annotations[key];
    if (!ann) return;
    const el = document.querySelector(`#epub-pane [data-block-id="${ann.block_id}"]`);
    if (el) {
        selectBlock(el);
        scrollTopToCenter(el, document.getElementById('epub-pane'));
    }
    e.target.value = ''; // reset to placeholder
});

// Keyboard shortcuts.
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { closePanel(); return; }

    // Cmd+Plus/Minus: per-pane zoom.
    if ((e.metaKey || e.ctrlKey) && (e.key === '=' || e.key === '+' || e.key === '-')) {
        if (!activePane) return;
        e.preventDefault();
        const paneId = activePane === 'pdf' ? 'pdf-pane'
            : activePane === 'fixed' ? 'fixed-pane' : 'epub-pane';
        const pane = document.getElementById(paneId);
        const delta = (e.key === '-') ? -ZOOM_STEP : ZOOM_STEP;
        const newZoom = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN,
            paneZoom[activePane] + delta));
        paneZoom[activePane] = newZoom;
        pane.style.zoom = newZoom;
        // Rebuild anchor table since element positions changed.
        buildAnchorTable();
        return;
    }

    // Left/right arrows: page-by-page navigation in the PDF pane.
    // Skip if user is typing in an input/textarea.
    if (e.target.tagName === 'TEXTAREA' || e.target.tagName === 'INPUT') return;
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        const pdfPane = document.getElementById('pdf-pane');
        const paneRect = pdfPane.getBoundingClientRect();
        const midY = paneRect.top + paneRect.height / 3;
        // Find current page visible at the 1/3 point.
        let currentPage = 1;
        for (const w of pdfPane.querySelectorAll('.pdf-page-wrapper')) {
            const r = w.getBoundingClientRect();
            if (r.top <= midY && r.bottom > midY) {
                currentPage = parseInt(w.getAttribute('data-page'));
                break;
            }
        }
        const targetPage = e.key === 'ArrowRight'
            ? Math.min(currentPage + 1, pdfDoc.numPages)
            : Math.max(currentPage - 1, 1);
        const wrapper = pdfPane.querySelector(`.pdf-page-wrapper[data-page="${targetPage}"]`);
        if (wrapper) {
            const wRect = wrapper.getBoundingClientRect();
            pdfPane.scrollTo({
                top: pdfPane.scrollTop + (wRect.top - paneRect.top),
                behavior: 'smooth'
            });
        }
    }
});
// Click outside the panel or a block dismisses it.
document.getElementById('epub-pane').addEventListener('click', (e) => {
    if (!e.target.closest('[data-block-id]') && !e.target.closest('.annotation-panel')) {
        closePanel();
    }
});

// ---- Custom dropdown panels ----

window.closeDropdown = function(id) {
    document.getElementById(id).classList.remove('visible');
};

function positionDropdown(btnId, panelId) {
    const btn = document.getElementById(btnId);
    const panel = document.getElementById(panelId);
    const rect = btn.getBoundingClientRect();
    // Position below the button, accounting for html zoom.
    const htmlZoom = parseFloat(getComputedStyle(document.documentElement).zoom) || 1;
    panel.style.top = (rect.bottom / htmlZoom + 4) + 'px';
    panel.style.left = (rect.left / htmlZoom) + 'px';
}

function toggleDropdown(btnId, panelId) {
    const panel = document.getElementById(panelId);
    // Close the other dropdown.
    const otherId = panelId === 'contents-dropdown' ? 'annotations-dropdown' : 'contents-dropdown';
    document.getElementById(otherId).classList.remove('visible');

    if (panel.classList.contains('visible')) {
        panel.classList.remove('visible');
    } else {
        positionDropdown(btnId, panelId);
        panel.classList.add('visible');
    }
}

document.getElementById('contents-btn').addEventListener('click', () => {
    populateContentsDropdown();
    toggleDropdown('contents-btn', 'contents-dropdown');
});

document.getElementById('annotations-btn').addEventListener('click', () => {
    populateAnnotationsDropdown();
    toggleDropdown('annotations-btn', 'annotations-dropdown');
});

function populateContentsDropdown() {
    const list = document.getElementById('contents-list');
    const sel = document.getElementById('chapter-select');
    list.innerHTML = '';
    chapters.forEach((ch, i) => {
        const item = document.createElement('div');
        item.className = 'dropdown-item' + (sel.value === ch.filename ? ' active' : '');
        const left = document.createElement('div');
        left.className = 'dropdown-item-left';
        const num = document.createElement('span');
        num.className = 'dropdown-item-num';
        num.textContent = (i + 1);
        const title = document.createElement('span');
        title.className = 'dropdown-item-title';
        title.textContent = ch.title || ch.filename;
        left.appendChild(num);
        left.appendChild(title);
        item.appendChild(left);
        item.addEventListener('click', () => {
            sel.value = ch.filename;
            sel.dispatchEvent(new Event('change'));
            closeDropdown('contents-dropdown');
        });
        list.appendChild(item);
    });
    const footer = document.getElementById('contents-footer');
    const numPages = pdfDoc ? pdfDoc.numPages : '?';
    footer.textContent = chapters.length + ' sections \u00b7 ' + numPages + ' pages';
}

function populateAnnotationsDropdown() {
    const list = document.getElementById('annotations-list');
    list.innerHTML = '';
    const keys = Object.keys(annotations).sort();
    if (keys.length === 0) {
        const empty = document.createElement('div');
        empty.style.cssText = 'padding: 18px; text-align: center; color: #6B7B6B; font-size: 12px;';
        empty.textContent = 'No annotations yet';
        list.appendChild(empty);
    } else {
        keys.forEach((key, i) => {
            const ann = annotations[key];
            const item = document.createElement('div');
            item.className = 'dropdown-item';
            const left = document.createElement('div');
            left.className = 'dropdown-item-left';
            const num = document.createElement('span');
            num.className = 'dropdown-item-num';
            num.textContent = (i + 1);
            const title = document.createElement('span');
            title.className = 'dropdown-item-title';
            const preview = ann.instruction.substring(0, 40) + (ann.instruction.length > 40 ? '...' : '');
            title.textContent = ann.block_id + ': ' + preview;
            left.appendChild(num);
            left.appendChild(title);
            item.appendChild(left);
            item.addEventListener('click', () => {
                closeDropdown('annotations-dropdown');
                const el = document.querySelector('#epub-pane [data-block-id="' + ann.block_id + '"]');
                if (el) {
                    selectBlock(el);
                    scrollTopToCenter(el, document.getElementById('epub-pane'));
                }
            });
            list.appendChild(item);
        });
    }
    const footer = document.getElementById('annotations-footer');
    footer.textContent = keys.length + ' annotation' + (keys.length !== 1 ? 's' : '');
}

// Close dropdowns when clicking outside.
document.addEventListener('click', (e) => {
    if (!e.target.closest('.dropdown-panel') && !e.target.closest('.toolbar-btn')) {
        closeDropdown('contents-dropdown');
        closeDropdown('annotations-dropdown');
    }
});

</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class ViewerHandler(SimpleHTTPRequestHandler):
    epub_path = None
    pdf_path = None
    chapters = None
    styles = None
    images = None
    slug = None
    block_map = None
    page_sizes = None
    fixed_chapters = None
    fixed_styles = None
    fixed_images = None

    def do_GET(self):
        if self.path in ("/", ""):
            self._send_html(HTML)
        elif self.path == "/pdf":
            self._serve_pdf()
        elif self.path == "/chapters":
            self._serve_chapters()
        elif self.path.startswith("/chapter/"):
            filename = self.path[len("/chapter/"):]
            self._serve_chapter(filename)
        elif self.path == "/style.css":
            self._serve_style()
        elif self.path.startswith("/images/"):
            self._serve_image(self.path[len("/images/"):])
        elif self.path == "/annotations":
            self._serve_annotations()
        elif self.path == "/block-map":
            self._json_response(self.block_map or {})
        elif self.path == "/page-sizes":
            self._json_response(self.page_sizes or {})
        elif self.path == "/has-fixed":
            self._json_response({"has_fixed": self.fixed_chapters is not None})
        elif self.path == "/fixed/chapters":
            if not self.fixed_chapters:
                self.send_error(404)
            else:
                self._serve_chapters_from(self.fixed_chapters)
        elif self.path.startswith("/fixed/chapter/"):
            filename = self.path[len("/fixed/chapter/"):]
            self._serve_chapter_from(self.fixed_chapters or [], filename)
        elif self.path == "/fixed/style.css":
            css = "\n".join(self.fixed_styles.values()) if self.fixed_styles else ""
            self.send_response(200)
            self.send_header("Content-Type", "text/css")
            self.end_headers()
            self.wfile.write(css.encode())
        elif self.path.startswith("/fixed/images/"):
            self._serve_image_from(self.fixed_images or {}, self.path[len("/fixed/images/"):])
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else {}
        if self.path == "/annotations":
            self._save_annotation(body)
        else:
            self.send_error(404)

    def do_DELETE(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else {}
        if self.path == "/annotations":
            self._delete_annotation(body)
        else:
            self.send_error(404)

    def _send_html(self, html):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(html.encode())

    def _json_response(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def _serve_pdf(self):
        if not self.pdf_path or not Path(self.pdf_path).exists():
            self.send_error(404, "No PDF specified")
            return
        data = Path(self.pdf_path).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _serve_chapters(self):
        self._serve_chapters_from(self.chapters)

    def _serve_chapters_from(self, chapter_list):
        result = []
        for i, ch in enumerate(chapter_list):
            result.append({
                "index": i,
                "filename": ch["filename"],
                "title": ch["title"],
            })
        self._json_response(result)

    def _serve_chapter(self, filename):
        self._serve_chapter_from(self.chapters, filename)

    def _serve_chapter_from(self, chapter_list, filename):
        for ch in chapter_list:
            if ch["filename"] == filename:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(ch["content"].encode("utf-8"))
                return
        self.send_error(404, f"Chapter not found: {filename}")

    def _serve_style(self):
        css = "\n".join(self.styles.values()) if self.styles else ""
        self.send_response(200)
        self.send_header("Content-Type", "text/css")
        self.end_headers()
        self.wfile.write(css.encode())

    def _serve_image(self, path):
        self._serve_image_from(self.images, path)

    def _serve_image_from(self, image_map, path):
        for name, data in image_map.items():
            if name.endswith(path) or name.split("/")[-1] == path.split("/")[-1]:
                ext = path.rsplit(".", 1)[-1].lower()
                media = {
                    "png": "image/png", "jpg": "image/jpeg",
                    "jpeg": "image/jpeg", "gif": "image/gif",
                    "svg": "image/svg+xml", "webp": "image/webp",
                }.get(ext, "application/octet-stream")
                self.send_response(200)
                self.send_header("Content-Type", media)
                self.end_headers()
                self.wfile.write(data)
                return
        self.send_error(404)

    def _serve_annotations(self):
        edits_dir = Path(self.epub_path).parent / "edits"
        if not edits_dir.is_dir():
            self._json_response([])
            return
        annotations = []
        for md_file in sorted(edits_dir.glob("*.md")):
            text = md_file.read_text()
            m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.DOTALL)
            if not m:
                continue
            fields = {}
            for line in m.group(1).strip().splitlines():
                key, _, val = line.partition(":")
                fields[key.strip()] = val.strip().strip('"').strip("'")
            annotations.append({
                "chapter": fields.get("chapter", ""),
                "block_id": fields.get("block_id", ""),
                "anchor": fields.get("anchor", ""),
                "instruction": m.group(2).strip(),
                "file": str(md_file),
            })
        self._json_response(annotations)

    def _annotation_path(self, chapter, block_id):
        """Canonical path for an annotation: outputs/<slug>/edits/<chapter_stem>-<block_id>.md"""
        chapter_stem = chapter.replace(".xhtml", "").replace(".html", "")
        return Path(self.epub_path).parent / "edits" / f"{chapter_stem}-{block_id}.md"

    def _save_annotation(self, body):
        chapter = body.get("chapter", "")
        block_id = body.get("block_id", "")
        anchor = body.get("anchor", "")
        instruction = body.get("instruction", "")

        if not block_id or not instruction:
            self._json_response({"error": "block_id and instruction required"})
            return

        path = self._annotation_path(chapter, block_id)
        path.parent.mkdir(parents=True, exist_ok=True)

        content = (
            f"---\n"
            f"chapter: {chapter}\n"
            f"block_id: {block_id}\n"
            f'anchor: "{anchor}"\n'
            f"---\n\n"
            f"{instruction}\n"
        )
        path.write_text(content)
        self._json_response({"path": str(path)})

    def _delete_annotation(self, body):
        chapter = body.get("chapter", "")
        block_id = body.get("block_id", "")
        path = self._annotation_path(chapter, block_id)
        if path.exists():
            path.unlink()
            self._json_response({"deleted": str(path)})
        else:
            self._json_response({"error": "annotation not found"})

    def log_message(self, format, *args):
        print(f"  {args[0]}")


def main():
    ap = argparse.ArgumentParser(
        description="Side-by-side PDF/EPUB viewer",
        usage="%(prog)s inputs/<name> [--port PORT]",
    )
    ap.add_argument("input", help="Input directory (e.g. inputs/shattered)")
    ap.add_argument("--port", type=int, default=8081)
    args = ap.parse_args()

    input_dir = Path(args.input)
    slug = input_dir.name
    pdf_path = input_dir / f"{slug}.pdf"
    if not pdf_path.exists():
        sys.exit(f"PDF not found: {pdf_path}")

    epub_path = Path("outputs") / slug / f"{slug}-unedited.epub"
    if not epub_path.exists():
        sys.exit(f"EPUB not found: {epub_path}\n  Run: python convert.py {input_dir}")

    print(f"Loading EPUB: {epub_path}")
    chapters, styles, images = load_epub(str(epub_path))
    block_map = load_block_map(epub_path)
    page_sizes = load_page_sizes(epub_path)
    print(f"  {len(chapters)} chapters, {len(images)} images, {len(block_map)} blocks mapped, {len(page_sizes)} page sizes")

    # Check for edited EPUB
    fixed_path = epub_path.with_name(f"{slug}.epub")
    fixed_chapters = fixed_styles = fixed_images = None
    if fixed_path.exists():
        print(f"Loading fixed EPUB: {fixed_path}")
        fixed_chapters, fixed_styles, fixed_images = load_epub(str(fixed_path))
        print(f"  {len(fixed_chapters)} chapters, {len(fixed_images)} images")

    ViewerHandler.epub_path = str(epub_path)
    ViewerHandler.pdf_path = str(pdf_path)
    ViewerHandler.chapters = chapters
    ViewerHandler.styles = styles
    ViewerHandler.images = images
    ViewerHandler.slug = slug
    ViewerHandler.block_map = block_map
    ViewerHandler.page_sizes = page_sizes
    ViewerHandler.fixed_chapters = fixed_chapters
    ViewerHandler.fixed_styles = fixed_styles
    ViewerHandler.fixed_images = fixed_images

    server = HTTPServer(("127.0.0.1", args.port), ViewerHandler)
    print(f"\nViewer running at http://127.0.0.1:{args.port}")
    print(f"  PDF:  {pdf_path}")
    print(f"  EPUB: {epub_path}")
    if fixed_chapters:
        print(f"  Fixed: {fixed_path}")
    print("Press Ctrl+C to stop.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
