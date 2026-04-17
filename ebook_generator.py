"""Ebook generator — transforms YouTube transcripts into a structured book.

Uses Zhipu AI GLM-5 via OpenAI-compatible API to:
1. Analyze transcripts and propose book structure
2. Rewrite content into clean, deduplicated prose
3. Compile into PDF and EPUB formats
"""

import io
import json
import logging
import os
import re
import time
from datetime import datetime

from openai import OpenAI

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# AI Client
# ---------------------------------------------------------------------------

def create_ai_client():
    """Create OpenAI-compatible client for Zhipu GLM-5."""
    api_key = os.environ.get("ZHIPU_API_KEY")
    if not api_key:
        raise ValueError("ZHIPU_API_KEY environment variable is not set")
    return OpenAI(
        api_key=api_key,
        base_url="https://open.bigmodel.cn/api/paas/v4",
    )


def _chat(client, system_prompt, user_prompt, json_mode=False, max_tokens=4096):
    """Send a chat completion request to GLM-5."""
    kwargs = {
        "model": "glm-4-plus",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": max_tokens,
        "temperature": 0.7,
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    response = client.chat.completions.create(**kwargs)
    return response.choices[0].message.content


# ---------------------------------------------------------------------------
# Phase 1: Analyze content and propose structure
# ---------------------------------------------------------------------------

ANALYZE_SYSTEM = """You are a professional book editor. Your job is to analyze a collection of video transcripts and propose an optimal book structure.

Rules:
- Group related content into thematic chapters
- Identify duplicated or overlapping topics that should be merged
- Propose a compelling book title and subtitle
- Order chapters in a logical progression (beginner to advanced, or chronological narrative, or thematic grouping — whatever fits best)
- Each chapter should draw from one or more source transcripts
- Write a brief description of what each chapter should cover

Return ONLY valid JSON with this exact structure:
{
  "book_title": "string",
  "subtitle": "string",
  "introduction_brief": "2-3 sentence overview of what this book covers",
  "chapters": [
    {
      "title": "Chapter title",
      "description": "What this chapter covers and its purpose",
      "source_indices": [0, 2, 5],
      "dedup_notes": "Notes on what overlapping content to merge or skip"
    }
  ]
}"""


def analyze_content(client, transcripts):
    """Analyze transcripts and propose book structure.

    Args:
        client: OpenAI-compatible client
        transcripts: list of {"title": str, "text": str}

    Returns:
        dict with book_title, subtitle, introduction_brief, chapters
    """
    summaries = []
    for i, t in enumerate(transcripts):
        preview = t["text"][:500] if t["text"] else "(empty)"
        summaries.append(f"[{i}] Title: {t['title']}\nPreview: {preview}\n")

    user_prompt = (
        f"I have {len(transcripts)} video transcripts to turn into a book.\n\n"
        + "\n".join(summaries)
    )

    raw = _chat(client, ANALYZE_SYSTEM, user_prompt, json_mode=True, max_tokens=4096)

    try:
        structure = json.loads(raw)
    except json.JSONDecodeError:
        # Try to extract JSON from the response
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match:
            structure = json.loads(match.group())
        else:
            raise ValueError("Failed to parse book structure from AI response")

    return structure


# ---------------------------------------------------------------------------
# Phase 2: Write chapters
# ---------------------------------------------------------------------------

CHAPTER_SYSTEM = """You are a professional author writing a book chapter. Transform the provided transcript material into polished, well-structured prose.

Strict rules:
1. Write clean, flowing prose with proper paragraphs — NOT a transcript
2. Remove ALL YouTube references: no channel names, "subscribe", "like", "click the bell", "in this video", "hey guys", "welcome back", intros, outros
3. Remove filler words, verbal tics, and repetitive phrases
4. Merge overlapping content — never repeat the same idea twice
5. Organize content logically within the chapter with clear sections
6. Use subheadings (marked with ##) to break up long chapters
7. This must read like it was WRITTEN as a book, not transcribed from video
8. Maintain the original knowledge and insights — don't add facts that aren't in the source
9. Keep the tone professional but accessible"""


def write_chapter(client, chapter_info, relevant_transcripts):
    """Rewrite transcripts into a polished book chapter.

    Args:
        client: OpenAI-compatible client
        chapter_info: dict with title, description, dedup_notes
        relevant_transcripts: list of {"title": str, "text": str}

    Returns:
        str: Chapter content in clean prose
    """
    combined_text = ""
    for t in relevant_transcripts:
        text = t["text"] or ""
        # Truncate individual transcripts if very long
        if len(text) > 50000:
            text = text[:50000] + "\n[...content truncated for length...]"
        combined_text += f"\n--- Source: {t['title']} ---\n{text}\n"

    # Cap total input
    if len(combined_text) > 100000:
        combined_text = combined_text[:100000]

    user_prompt = (
        f"Chapter title: {chapter_info['title']}\n"
        f"Chapter description: {chapter_info.get('description', '')}\n"
        f"Deduplication notes: {chapter_info.get('dedup_notes', 'None')}\n\n"
        f"Source material:\n{combined_text}"
    )

    return _chat(client, CHAPTER_SYSTEM, user_prompt, max_tokens=8192)


# ---------------------------------------------------------------------------
# Phase 2b: Write introduction
# ---------------------------------------------------------------------------

INTRO_SYSTEM = """You are a professional author writing a book introduction. Write a compelling introduction that:
1. Sets up what the reader will learn
2. Explains why this knowledge matters
3. Gives a brief overview of the book's structure
4. Is engaging and makes the reader want to continue
5. Is 3-5 paragraphs long
6. Contains NO references to YouTube, videos, channels, or transcripts — this is a BOOK"""


def write_introduction(client, book_title, subtitle, chapters):
    """Generate a book introduction.

    Args:
        client: OpenAI-compatible client
        book_title: str
        subtitle: str
        chapters: list of {"title": str, "description": str}

    Returns:
        str: Introduction text
    """
    chapter_overview = "\n".join(
        f"- Chapter {i+1}: {ch['title']} — {ch.get('description', '')}"
        for i, ch in enumerate(chapters)
    )

    user_prompt = (
        f"Book title: {book_title}\n"
        f"Subtitle: {subtitle}\n\n"
        f"Chapters:\n{chapter_overview}"
    )

    return _chat(client, INTRO_SYSTEM, user_prompt, max_tokens=4096)


# ---------------------------------------------------------------------------
# Phase 3a: Compile PDF
# ---------------------------------------------------------------------------

def compile_pdf(book_title, subtitle, introduction, chapters):
    """Generate a professional PDF ebook.

    Args:
        book_title: str
        subtitle: str
        introduction: str
        chapters: list of {"title": str, "content": str}

    Returns:
        bytes: PDF file content
    """
    from fpdf import FPDF

    class EbookPDF(FPDF):
        def footer(self):
            if self.page_no() > 1:  # No footer on cover
                self.set_y(-15)
                self.set_font("Helvetica", "I", 8)
                self.set_text_color(140, 140, 140)
                self.cell(0, 10, f"Page {self.page_no() - 1}", align="C")

    pdf = EbookPDF(unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=20)
    page_w = pdf.w
    margin = 20

    # --- Cover Page ---
    pdf.add_page()
    pdf.set_fill_color(245, 245, 248)
    pdf.rect(0, 0, page_w, pdf.h, "F")

    # Decorative top bar
    pdf.set_fill_color(99, 102, 241)  # Indigo accent
    pdf.rect(0, 0, page_w, 4, "F")

    # Title
    pdf.set_y(80)
    pdf.set_font("Helvetica", "B", 32)
    pdf.set_text_color(30, 30, 40)
    pdf.multi_cell(page_w - margin * 2, 14, book_title, align="C")

    # Subtitle
    pdf.set_y(pdf.get_y() + 8)
    pdf.set_font("Helvetica", "", 16)
    pdf.set_text_color(100, 100, 115)
    pdf.multi_cell(page_w - margin * 2, 8, subtitle, align="C")

    # Date and count
    pdf.set_y(pdf.get_y() + 20)
    pdf.set_font("Helvetica", "", 11)
    pdf.set_text_color(140, 140, 150)
    date_str = datetime.now().strftime("%B %Y")
    pdf.cell(page_w - margin * 2, 8, f"{date_str}  |  {len(chapters)} Chapters", align="C")

    # Decorative bottom bar
    pdf.set_fill_color(99, 102, 241)
    pdf.rect(0, pdf.h - 4, page_w, 4, "F")

    # --- Table of Contents ---
    pdf.add_page()
    pdf.set_text_color(30, 30, 40)
    pdf.set_font("Helvetica", "B", 24)
    pdf.cell(0, 15, "Contents", ln=True)
    pdf.ln(8)

    pdf.set_font("Helvetica", "", 12)
    for i, ch in enumerate(chapters):
        pdf.set_text_color(99, 102, 241)
        pdf.set_font("Helvetica", "B", 12)
        prefix = f"Chapter {i + 1}:  "
        pdf.cell(pdf.get_string_width(prefix), 10, prefix)
        pdf.set_text_color(50, 50, 60)
        pdf.set_font("Helvetica", "", 12)
        pdf.multi_cell(0, 10, ch["title"])
        pdf.ln(2)

    # --- Introduction ---
    pdf.add_page()
    pdf.set_text_color(30, 30, 40)
    pdf.set_font("Helvetica", "B", 22)
    pdf.cell(0, 12, "Introduction", ln=True)
    pdf.ln(4)

    # Accent line under heading
    pdf.set_draw_color(99, 102, 241)
    pdf.set_line_width(0.8)
    pdf.line(margin, pdf.get_y(), margin + 40, pdf.get_y())
    pdf.ln(8)

    _write_body_text(pdf, introduction, margin)

    # --- Chapters ---
    for i, ch in enumerate(chapters):
        pdf.add_page()
        pdf.set_text_color(99, 102, 241)
        pdf.set_font("Helvetica", "", 13)
        pdf.cell(0, 8, f"Chapter {i + 1}", ln=True)

        pdf.set_text_color(30, 30, 40)
        pdf.set_font("Helvetica", "B", 20)
        pdf.multi_cell(0, 10, ch["title"])
        pdf.ln(2)

        # Accent line
        pdf.set_draw_color(99, 102, 241)
        pdf.set_line_width(0.8)
        pdf.line(margin, pdf.get_y(), margin + 40, pdf.get_y())
        pdf.ln(8)

        _write_body_text(pdf, ch["content"], margin)

    buf = io.BytesIO()
    pdf.output(buf)
    return buf.getvalue()


def _write_body_text(pdf, text, margin):
    """Write body text with subheading support."""
    pdf.set_text_color(50, 50, 60)

    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            pdf.ln(4)
            continue

        # Subheading (## Heading)
        if stripped.startswith("## "):
            pdf.ln(6)
            pdf.set_font("Helvetica", "B", 14)
            pdf.set_text_color(30, 30, 40)
            pdf.multi_cell(0, 8, stripped[3:])
            pdf.ln(3)
            pdf.set_text_color(50, 50, 60)
            continue

        # Regular paragraph text
        pdf.set_font("Helvetica", "", 11)
        pdf.multi_cell(0, 6, stripped)
        pdf.ln(2)


# ---------------------------------------------------------------------------
# Phase 3b: Compile EPUB
# ---------------------------------------------------------------------------

def compile_epub(book_title, subtitle, introduction, chapters):
    """Generate an EPUB3 ebook.

    Args:
        book_title: str
        subtitle: str
        introduction: str
        chapters: list of {"title": str, "content": str}

    Returns:
        bytes: EPUB file content
    """
    from ebooklib import epub

    book = epub.EpubBook()

    # Metadata
    book.set_identifier(f"transcript-ebook-{int(time.time())}")
    book.set_title(book_title)
    book.set_language("en")
    book.add_metadata("DC", "description", subtitle)
    book.add_metadata("DC", "date", datetime.now().strftime("%Y-%m-%d"))

    # CSS
    style = epub.EpubItem(
        uid="style",
        file_name="style/default.css",
        media_type="text/css",
        content=_epub_css().encode("utf-8"),
    )
    book.add_item(style)

    # Cover page
    cover_html = f"""
    <div class="cover">
        <h1>{_escape_html(book_title)}</h1>
        <p class="subtitle">{_escape_html(subtitle)}</p>
        <p class="meta">{datetime.now().strftime("%B %Y")} &middot; {len(chapters)} Chapters</p>
    </div>
    """
    cover_chapter = epub.EpubHtml(
        title="Cover", file_name="cover.xhtml", lang="en"
    )
    cover_chapter.set_content(_wrap_html("Cover", cover_html).encode("utf-8"))
    cover_chapter.add_item(style)
    book.add_item(cover_chapter)

    # Introduction
    intro_html = _markdown_to_html(introduction)
    intro_chapter = epub.EpubHtml(
        title="Introduction", file_name="introduction.xhtml", lang="en"
    )
    intro_chapter.set_content(_wrap_html("Introduction", f"<h1>Introduction</h1>{intro_html}").encode("utf-8"))
    intro_chapter.add_item(style)
    book.add_item(intro_chapter)

    # Chapters
    epub_chapters = []
    for i, ch in enumerate(chapters):
        body_html = _markdown_to_html(ch["content"])
        chapter_html = (
            f'<p class="chapter-label">Chapter {i + 1}</p>'
            f"<h1>{_escape_html(ch['title'])}</h1>"
            f"{body_html}"
        )
        ep_ch = epub.EpubHtml(
            title=f"Chapter {i + 1}: {ch['title']}",
            file_name=f"chapter_{i + 1}.xhtml",
            lang="en",
        )
        ep_ch.set_content(_wrap_html(ch["title"], chapter_html).encode("utf-8"))
        ep_ch.add_item(style)
        book.add_item(ep_ch)
        epub_chapters.append(ep_ch)

    # Table of contents and spine
    book.toc = [
        epub.Link("introduction.xhtml", "Introduction", "intro"),
    ] + [
        epub.Link(f"chapter_{i+1}.xhtml", f"Chapter {i+1}: {ch['title']}", f"ch{i+1}")
        for i, ch in enumerate(chapters)
    ]

    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())

    book.spine = ["nav", cover_chapter, intro_chapter] + epub_chapters

    buf = io.BytesIO()
    epub.write_epub(buf, book)
    return buf.getvalue()


def _epub_css():
    """Return CSS for the EPUB."""
    return """
body {
    font-family: Georgia, "Times New Roman", serif;
    line-height: 1.7;
    color: #2a2a2a;
    margin: 1em;
    max-width: 40em;
}
h1 {
    font-size: 1.8em;
    margin-bottom: 0.5em;
    color: #1a1a2e;
    line-height: 1.3;
}
h2 {
    font-size: 1.3em;
    margin-top: 1.5em;
    margin-bottom: 0.5em;
    color: #2a2a4e;
}
p {
    margin-bottom: 0.8em;
    text-align: justify;
}
.cover {
    text-align: center;
    padding-top: 30%;
}
.cover h1 {
    font-size: 2.2em;
    color: #1a1a2e;
    margin-bottom: 0.3em;
}
.cover .subtitle {
    font-size: 1.2em;
    color: #666;
    font-style: italic;
}
.cover .meta {
    margin-top: 2em;
    font-size: 0.9em;
    color: #999;
}
.chapter-label {
    font-size: 0.9em;
    color: #6366f1;
    text-transform: uppercase;
    letter-spacing: 0.1em;
    margin-bottom: 0.2em;
}
"""


def _escape_html(text):
    """Escape HTML special characters."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _markdown_to_html(text):
    """Convert simple markdown (## headings, paragraphs) to HTML."""
    html_parts = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("## "):
            html_parts.append(f"<h2>{_escape_html(stripped[3:])}</h2>")
        else:
            html_parts.append(f"<p>{_escape_html(stripped)}</p>")
    return "\n".join(html_parts)


def _wrap_html(title, body):
    """Wrap content in a valid XHTML document."""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml">
<head>
    <title>{_escape_html(title)}</title>
    <link rel="stylesheet" href="style/default.css" type="text/css"/>
</head>
<body>
{body}
</body>
</html>"""


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def generate_ebook(transcripts, progress_callback=None):
    """Full pipeline: analyze → write → compile.

    Args:
        transcripts: list of {"title": str, "text": str}
        progress_callback: optional callable(stage: str, detail: str)

    Returns:
        dict with keys: book_title, subtitle, pdf_bytes, epub_bytes
    """
    def _progress(stage, detail=""):
        if progress_callback:
            progress_callback(stage, detail)
        logger.info("Ebook generation [%s]: %s", stage, detail)

    client = create_ai_client()

    # Phase 1: Analyze
    _progress("analyzing", "Analyzing transcripts and planning book structure...")
    structure = analyze_content(client, transcripts)
    book_title = structure["book_title"]
    subtitle = structure.get("subtitle", "")
    chapter_plans = structure.get("chapters", [])

    if not chapter_plans:
        raise ValueError("AI returned no chapters — cannot generate ebook")

    _progress("analyzed", f"Planned {len(chapter_plans)} chapters: {book_title}")

    # Phase 2: Write chapters
    written_chapters = []
    for i, ch_plan in enumerate(chapter_plans):
        _progress("writing", f"Writing chapter {i + 1}/{len(chapter_plans)}: {ch_plan['title']}")

        # Gather source transcripts for this chapter
        source_indices = ch_plan.get("source_indices", [])
        relevant = [
            transcripts[idx]
            for idx in source_indices
            if idx < len(transcripts)
        ]
        # Fallback: if no valid indices, use all transcripts
        if not relevant:
            relevant = transcripts

        content = write_chapter(client, ch_plan, relevant)
        written_chapters.append({
            "title": ch_plan["title"],
            "content": content,
        })

        # Brief pause between API calls
        time.sleep(0.5)

    # Write introduction
    _progress("writing", "Writing introduction...")
    introduction = write_introduction(client, book_title, subtitle, chapter_plans)

    # Phase 3: Compile
    _progress("compiling", "Generating PDF...")
    pdf_bytes = compile_pdf(book_title, subtitle, introduction, written_chapters)

    _progress("compiling", "Generating EPUB...")
    epub_bytes = compile_epub(book_title, subtitle, introduction, written_chapters)

    _progress("done", "Ebook generation complete!")

    return {
        "book_title": book_title,
        "subtitle": subtitle,
        "pdf_bytes": pdf_bytes,
        "epub_bytes": epub_bytes,
    }
