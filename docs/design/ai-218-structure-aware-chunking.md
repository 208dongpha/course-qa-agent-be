# AI-218 — Structure-aware document chunking

The backend uses native PDF bookmarks, a verified printed table of contents, or Markdown headings to attach clean chapter and section metadata to searchable chunks while keeping `page_content` faithful to cleaned source text. Structure detection runs deterministically and locally without LLM calls; Gemini only receives text during embedding.

The shipped default corresponds to evaluation variant **C1** (full structure-aware `auto` routing with same-page small-chunk coalescing enabled): `CHUNKING_STRATEGY=auto`, `CHUNK_SIZE=800`, `CHUNK_OVERLAP=120`, and `MIN_CHUNK_SIZE=250`. Setting `CHUNKING_STRATEGY=legacy` restores the original [AI-51](ai-51-document-chunking.md) heading-and-recursive pipeline without code changes. [AI-218](https://ai03.atlassian.net/browse/AI-218)

## Scope and architecture

This feature extends the [AI-51](ai-51-document-chunking.md) ingestion pipeline on branch `feat/Implementation_OptimeChunking` (based on `origin/main` at `86359bb`).

| Module | Role in structure-aware chunking |
| --- | --- |
| `app/config/config.py` | Adds `CHUNKING_STRATEGY` (`"auto"` \| `"legacy"`, default `"auto"`) and `MIN_CHUNK_SIZE` (default `250`, `>= 0`) alongside existing `CHUNK_SIZE=800` and `CHUNK_OVERLAP=120`. |
| `app/services/ingestion/fences.py` | Shared CommonMark-aware fenced code parser (`FENCE_LINE`, `fence_after`, `outside_fences`, `fenced_ranges`) supporting triple/longer backtick and tilde fences with fast-paths for fence-free pages. |
| `app/services/ingestion/loader/pdf_loader.py` | Extracts native PDF bookmark trees (`[level, title, page]`) via `pymupdf.open(path).get_toc(simple=True)` into `metadata["outline"]` with safe fallback to `[]`. |
| `app/services/ingestion/cleaner.py` | Balances code fences opened across page boundaries, strips inline HTML formatting tags from headings only (preserving generics such as `<T>` and `<p>`), strips repeated running headers/footers and recurring long-book section margin templates outside fenced code, and exports `strip_emphasis`. |
| `app/services/ingestion/structure.py` | Deterministic router (`detect_structure`) choosing `passthrough`, `outline`, `toc_text`, `header`, or `flat`; parses English and Vietnamese contents lists, validates body matches, and classifies code-like headings and boilerplate intra-recipe sub-headings. |
| `app/services/ingestion/chunker.py` | Unified entry point `chunk_document` and `structure_chunker` (metadata-first hierarchy tracking, mid-page chapter boundary handling, line-level ToC pruning outside fences, line-aware oversized code splitting, and same-page coalescing with consistent `Header N` / `section_path` / `locator` truncation). |
| `app/services/ingestion_service.py` | Routes recognized syllabuses to `strategy="legacy"` and all other documents to `settings.chunking_strategy`, passing `parsed.get("metadata", {}).get("outline")` into `chunk_document`. |

## Previous ingestion on main

Baseline revision `86359bb` uses the same chunking path for every supported file type. The loader supplies physical page, slide, or sheet-row cues.

```mermaid
flowchart TD
    A["Processing document"] --> B["Load by file type and clean Markdown"]
    B --> C{"Recognized syllabus?"}
    C -->|Yes| D["Parse roadmap for later persistence"]
    C -->|No| E["Split by page or slide, then by Markdown headings"]
    D --> E
    E --> F["Carry parent headings and assign source locators"]
    F --> G["Drop bare headings and whole chunks containing dot leaders or Word bookmark errors"]
    G --> H["Recursive split at 800 characters with 120 overlap for prose and pack tables by row"]
    H --> I["Assign chunk_index and build embedding text from section, table header, and source"]
    I --> J["Recheck status, clear old points, embed with Gemini, upsert source chunks to Qdrant"]
    J --> K["Recheck status, activate eligible version, save applicable syllabus roadmap"]
```

## Ingestion on the implementation branch

```mermaid
flowchart TD
    A["Processing document"] --> B["Load Markdown, physical locators, and native PDF bookmarks"]
    B --> C["Balance page-edge code fences, clean headings, and strip repeated running margins"]
    C --> D{"Syllabus or legacy setting?"}
    D -->|Yes| L["Parse roadmap if applicable and use legacy Markdown heading and table pipeline"]
    D -->|No| E{"Slides or spreadsheet?"}
    E -->|Yes| L
    E -->|No| F{"Usable native outline?"}
    F -->|Yes| O["Assign outline hierarchy by physical page, respecting mid-page chapter starts"]
    F -->|No| G{"English or Vietnamese contents list matches the body?"}
    G -->|Yes| T["Apply matched contents entries to section metadata"]
    G -->|No| H{"At least two valid Markdown headings?"}
    H -->|Yes| P["Track heading hierarchy"]
    H -->|No| Q["Keep flat prose with its source locator"]
    O --> R["Remove recognized contents rows outside code fences and retain mixed-page body text"]
    T --> R
    P --> R
    Q --> R
    R --> S["Split prose, tables, and fenced code; coalesce compatible same-page short neighbors within 800 characters"]
    L --> U["Filter ToC lines outside fences, recursively split, preserve specialized locators"]
    S --> V["Assign chunk_index and build contextual embedding text"]
    U --> V
    V --> W["Recheck status, clear old points, embed with Gemini, upsert source chunks to Qdrant"]
    W --> X["Recheck status, activate eligible version, save applicable syllabus roadmap"]
```

Both diagrams show successful indexing. If processing stops during indexing, the worker rechecks the document state and removes partial writes. On failure it rolls back the session and records a failure reason for a document still in processing.

## Key design behaviors

- **Mid-page chapter transitions (`outline` route):** When a bookmarked level-1 chapter heading appears on page `N` after at least 80 characters of substantive body text from the prior chapter (`_chapter_starts_mid_page`), the preceding text stays attributed to the previous chapter/section until the new chapter heading is reached. Short prefix labels before the heading (such as `CHAPTER 2`) still join the new chapter.
- **Line-level contents filtering:** `_is_toc_line` and `_prune_toc_lines_and_check_body` remove only ToC-shaped rows and Word bookmark error rows outside fenced code, preserving legitimate dotted prose, `progress.....100` markers, GCC output, fixed-width `slice()` records, and OpenSSL dots across `outline`, `toc_text`, `header`, `flat`, `passthrough`, and `legacy` routes.
- **Running header/footer cleaning:** Standard margins require recurrence on at least half of `>= 5` pages, with targeted rules for repeated chapter headers, alternating publisher imprints, print URLs/page fractions, and structural running-header templates on long books (`>= 10` pages, `>= 5` pages matching `**<title> | <page>**`, `**<page> | <title>**`, or `**<sec> • <title> <page>**`). Lines inside fenced code blocks, headings, tables, captions, and distinct bold lines on short documents (`< 10` pages) are preserved.
- **Code-fence integrity:** Fitting fenced code blocks (`<= chunk_size`) remain intact. Oversized blocks are split by original source line, preserving leading indentation, blank lines, and fence language tags (both backtick and tilde fences). Single source lines wider than the available fence budget are sliced across wrapped chunks; if the fence wrapper itself exhausts `chunk_size`, the original block is sliced literally without data loss.
- **Metadata-consistent coalescing:** Adjacent short chunks (`< MIN_CHUNK_SIZE`) merge only when their combined length plus separator fits within `CHUNK_SIZE` and they share `document_id`, `page_number`, `slide_number`, `table_header`, and either the exact `section_path` or its first two levels. When two sibling subsections merge under a shared two-level parent, `_truncate_headers` drops deeper `Header N` fields and updates heading-based `locator` values so `Header N`, `section_path`, and `locator` remain consistent.

## Acceptance criteria and evidence

| Jira criterion | Implementation and evidence |
| --- | --- |
| AC-01 · Routing | `process_document` selects `legacy` for recognized syllabuses or `settings.chunking_strategy` via `chunk_document`. In `auto`, priority is specialized format (`passthrough` for slides/spreadsheets, recognizing `type` and `file_type`), native PDF `outline`, verified `toc_text`, Markdown `header`, then `flat`. |
| AC-02 · Contents and physical pages | `pdf_loader` reads physical bookmark destinations. Printed contents lists are pruned even when they fail the body-match threshold for hierarchy. Mixed pages retain body prose and fenced code while removing recognized contents rows. Zero chunks appear on the 17 annotated contents-only pages in the book corpus; physical page numbers remain unchanged. |
| AC-03 · Citations | Outline and heading titles flow into `section_path` and `Header N` metadata without injecting synthetic headings or escaping `#` inside `page_content`. Qdrant source text and contextual embedding strings (`build_chunk_context`) remain decoupled; citation and PDF-highlight suites pass unchanged. |
| AC-04 · Cleaning | Margin cleaning applies frequency thresholds plus long-book (`>= 10` pages) structural templates while protecting fenced code, captions, tables, headings, numeric body lines, and short handouts. Inline HTML tags are stripped from headings only while preserving `<T>` / `<p>`. |
| AC-05 · Section continuity | Code-like `#` lines (`#include`, `# x = 1`) and nested boilerplate labels (`Problem`, `Solution`, `Example`, `Ví dụ`, etc.) remain under the active topic; top-level headings (e.g., `# Note`) can start an independent topic. Mid-page bookmarked chapters do not retroactively overwrite preceding text from the previous chapter. |
| AC-06 · Chunk size | Fitting fences stay intact; oversized code splits by line preserving indentation, blank lines, and language tags within `CHUNK_SIZE`. Coalescing (`MIN_CHUNK_SIZE=250`) merges only compatible same-page neighbors and keeps `Header N`, `section_path`, and `locator` synchronized. |
| AC-07 · Compatibility | `legacy` and `passthrough` routes retain the AI-51 heading-and-recursive pipeline with shared line-level ToC filtering and cleaner hardening. All 6 slide fixtures (`eval/retrieval/corpus/`) match `main` (`86359bb`) bit-for-bit across 168 chunks (order, text, and metadata). |
| AC-08 · Verification | Local 4-book + 6-slide evaluation (below) verifies structural integrity, runtime speed, BM25 retrieval, and production Cross Encoder + Sibling Continuity on 70 questions. Automated unit, citation, highlight, and document tests pass with Ruff clean. Production Gemini embedding / end-to-end chat latency verification is tracked separately (see Scope and limitations). |

## Local evaluation summary

Evaluated on 25 November 2026 against clean `origin/main` (`86359bb`) using the same PyMuPDF4LLM extraction of four local technical books (1,160 pages total, 70 English questions: *C++ Tutorial*, *Introduction to Python Programming*, *IoT in C++*, and *Python Cookbook 3rd Ed.*) plus all six slide fixtures in `eval/retrieval/corpus/`.

| Metric | Main (`86359bb`, legacy) | Branch C2 (`auto`, `min=0`) | **Branch C1 (`auto`, `min=250`, default)** |
| --- | ---: | ---: | ---: |
| Indexed chunks | 4,015 | 3,530 | **3,402** (-15.3%) |
| Tiny chunks (`< 100` chars) | 280 | 121 | **86** (-69.3%) |
| Chunks on 17 annotated contents-only pages | 62 | 0 | **0** |
| Chunks containing a cut code fence | 83 | 0 | **0** |
| Contract violations (`\#` injected in `page_content`) | 0 | 0 | **0** |
| Correct chapter among scored chunks | 3,416 / 3,544 (96.4%) | 3,147 / 3,148 (100.0%) | **3,032 / 3,033 (100.0%)** |
| Heuristic `section_path` noise (`**` / `<u>` / header) | 2,830 | 11 | **11** (0 markup noise*) |
| Intact answer phrase regex matches (of 70) | 68 / 70 | 69 / 70 | **69 / 70*** |
| BM25 content MRR | 0.762 | 0.855 | **0.868** (+0.106) |
| BM25 path+content Hit@3 / Hit@5 / MRR | 87.1% / 91.4% / 0.766 | 92.9% / 94.3% / 0.839 | **92.9% / 95.7% / 0.839** |
| Cross Encoder Hit@3 / Hit@5 | 95.7% (67/70) | 97.1% (68/70) | **97.1% (68/70)** |
| Cross Encoder MRR | 0.874 | 0.914 | **0.917** (+0.043) |
| Post-Sibling Context Hit (`RERANK_TOP_K=6`) | 67 / 70 (95.7%) | 68 / 70 (97.1%) | **68 / 70 (97.1%)** |
| Questions below `0.45` score threshold | 2 / 70 (2.9%) | 2 / 70 (2.9%) | **2 / 70 (2.9%)** |
| Slide passthrough (`eval/retrieval/corpus/`) | 168 chunks | — | **6/6 identical (168 chunks)** |
| Local clean + chunk runtime (4 books, 3-run median) | 0.606 s (0.323 + 0.282) | — | **0.539 s (0.266 + 0.273, -11.1%)** |

\* Notes on residual heuristic counts:
- **Chapter attribution (3,032 / 3,033):** 100.0% across all three multi-chapter books (*C++ Tutorial* 47/47, *Intro to Python* 1,003/1,003, *Python Cookbook* 1,961/1,961). The single unheaded chunk is the browser print header on page 1 of *IoT in C++* before the first `#` heading.
- **`section_path` heuristic noise (11):** Zero actual formatting markup leaks; 9 entries are Python's literal `**kwargs` syntax in recipe 9.16 (*Python Cookbook*) and 2 are the literal heading `FAQs on C++ Tutorial`.
- **Intact answer phrase (69 / 70):** The single regex miss is *C++ Tutorial* page 33 where the raw PDF text contains an inline `<u>` tag (`<u>pre-processor directive in C++. It is used to include header</u> files`), intentionally preserved in body text for PDF highlight fidelity.
- **Runtime:** Measured as the sum of 3-run median wall times per book on cached extracted Markdown with cold structure caches on an idle CPU. Performance improvements (`str.replace` for invisible characters, fence/ToC fast-paths, cached title normalization, and short-doc fast-path) reduced runtime from `0.993 s` (+64% vs main) to `0.539 s` (-11.1% vs main), meeting the `+10%` overhead budget. Native PDF bookmark extraction (`pymupdf.open().get_toc()`) adds `~0.043 s` on the 706-page *Python Cookbook*.

## Scope, limitations, and deferred follow-ups

- **Rollout scope:** Applies to newly ingested documents and explicit reindexing. Existing Qdrant points keep their stored chunks until reindexed.
- **Evaluation boundaries:** The Cross Encoder metrics above score top-15 BM25 candidates within each book using `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1` and production Sibling Continuity. Online Gemini embeddings, bilingual translated-query expansion, production Qdrant retrieval, held-out bilingual questions, and end-to-end chat p50/p95 latency were not exercised in this local offline harness and remain a staging/production validation step.
- **Deferred experiments:** Same-page neighbor expansion and parent–child indexing (480/1,200) remain deferred follow-up experiments. Any parent–child rollout must first verify Qdrant vector-count cost, Gemini embedding quota impact, and Quiz's `fetch_document_chunks()` 20,000-character readback behavior.

## Verification

From the backend checkout (`be/`):

```sh
# Focused ingestion, citation, PDF highlight, and document suites
.venv/bin/pytest -q tests/services/ingestion tests/services/chat/test_citation_service.py tests/services/chat/test_pdf_highlight_service.py tests/test_documents.py

# Full offline backend suite (excluding live Gemini API embedding tests that require a live GOOGLE_API_KEY)
.venv/bin/pytest -q --deselect tests/services/embedding/test_gemini_embedding.py::test_gemini_embedding_real_api_documents --deselect tests/services/embedding/test_gemini_embedding.py::test_gemini_embedding_real_api_query

# Lint and whitespace checks
.venv/bin/ruff check .
git diff --check
```

Verified on 25 November 2026:
- Focused suite: **192 passed, 2 skipped** (the 2 skipped tests are PostgreSQL concurrency tests gated on `TEST_POSTGRES_URL`; run with `TEST_POSTGRES_URL=...` to execute them).
- Full offline backend suite: **1,438 passed, 7 skipped, 2 deselected** (0 failures).
- Ruff and `git diff --check`: clean.
