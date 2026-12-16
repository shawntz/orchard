# Orchard

A local literature-search workspace for the `eyeris` project: import search terms, review exact queries, retrieve scholarly records, consolidate duplicates, screen papers, inspect data links, and export an auditable research record.

**Version 0.2 is a working local foundation, not a completed implementation of every feature in the original specification.** It searches Europe PMC, PubMed, OpenAlex, Semantic Scholar and CORE, consolidates their records into one paper per work, and looks for full text across all of them plus Unpaywall, Crossref and arXiv. No real papers or fake demonstration results are preloaded. The supplied download includes the user's original terms document and five unapproved query drafts in its local database; these are excluded from GitHub by `.gitignore`.

## Start on your computer

Requires **Python 3.10 or later**. No third-party Python or JavaScript packages are required.

1. Extract the downloaded ZIP.
2. Open Terminal and change into the extracted `orchard` folder.
3. Run:

```bash
python3 -m orchard
```

4. Open **http://127.0.0.1:8765** in your browser.
5. Leave Terminal running. Press **Control-C** there to stop the app.

On Windows, use `py -3 -m orchard` if `python3` is unavailable.

A second port or a separate workspace can be selected explicitly:

```bash
python3 -m orchard --port 8766 --data-dir ./my-research-data
```

There is no build or install step. Run commands from the directory containing this README. The app binds only to `127.0.0.1` and, by default, has no multi-user authentication. Run only one app process per database.

**Shared/hosted use:** [docs/deploy-aws.md](docs/deploy-aws.md) walks through running Orchard for a team on AWS EC2 behind an HTTPS login proxy, with continuous S3 backup. Background jobs are visible to every signed-in user, and every action in the audit trail is recorded under the username that performed it.

## First research session

1. **Project & criteria:** enter the research question in your own words. Configure inclusion and exclusion criteria before screening. They are not inferred from example search restrictions.
2. **Search planner:** select the imported document, inspect its original wording and proposed concept groups. If starting from a clean Git clone, import the search terms `.txt` file through this page.
3. Tick a group to select all of its terms (or pick terms individually, filter by keyword, or Shift-click a range), then generate a draft. Any number of groups can be combined. OR joins terms within groups; AND joins the groups. You can also enter an exact query manually in Europe PMC Boolean syntax (quoted phrases, AND/OR/NOT, parentheses). Orchard translates it for each source; field tags such as `TITLE:` only run on Europe PMC.
4. Review the exact query. Use **Approve as a new version**, tick the sources to search, then **Run search**. Each source becomes its own run; records sharing a DOI, PMID, PMCID or arXiv ID become one paper that keeps every source's record. Default retrieval is capped at 300 records per attempt per source. No queries are run merely by importing a document or approving it.
5. **Search history:** inspect progress. A cap or failure is recorded as partial/failed, never complete. **Resume** continues an incomplete run; **Run fresh search** creates a new run. Reuse does not rerun a search.
6. **Paper library:** open a paper. Inspect its source records and discovery history. Screen title/abstract and full text separately. Record an exclusion reason when excluding.
   - **Read the article in Orchard:** under **Article PDF**, use **Find open-access PDF** (PMC open-access dataset, then PDF links listed by Europe PMC) or **Upload PDF** for articles you obtained through your library. The PDF opens in a reader docked beside the screening form and stays open while you record decisions. Use **Expand** for a larger view.
7. **Duplicate review:** inspect similar titles. Confirm a duplicate, keep distinct reports, or link related versions. Merge history and both records' screening decisions are retained.
8. **Full text & data:** **Find full text (all sources)** tries, in order: Europe PMC XML, PDF links already known from search metadata, PMCID/arXiv PDF routes, then live lookups by identifier (Europe PMC, Unpaywall, OpenAlex, Semantic Scholar, CORE, Crossref). It stops at the first source that returns XML or a real PDF; every attempt is audited. Retrieved PDFs are stored and downloadable from the paper page. You can also paste authorized plain text. Candidate links retain supporting passages. A reachable URL is distinct from a researcher-verified dataset. Record licenses and reprocessing feasibility in the Eyeris assessment fields.
9. **EyeLink finder:** on a paper, choose **Find EyeLink files** (optionally paste a PDF URL), or queue many papers from the **EyeLink finder** page. Orchard downloads the PDF, extracts its text and embedded links, finds data-repository links, lists those repositories, and reports `.edf`/`.asc` files. See [EyeLink finder](#eyelink-finder).
10. **Methods & statistics (pilot):** on an approved paper (latest screening decision **Include**, or an included repository project), **Extract methods & statistics** sends the stored full text to Claude. See [Methods & statistics extraction](#methods--statistics-extraction-pilot).
11. **Audit & export:** download a ZIP containing per-table CSVs, complete JSON, and a readable search-strategy report.

When offline, you can still import documents, plan queries, import actual Europe PMC `core` JSON responses, screen records, and export. The record import accepts either `{"resultList":{"result":[...]}}` or a record array. Each record requires `source` and `id`. Missing metadata remains null. Importing a provider file does not claim that Orchard performed a live search.

## What is implemented

- [x] Original text and SHA-256 preservation; line-based provenance for extracted term occurrences.
- [x] Rule-based concept suggestions; conservative exact normalization; reproducible query generation.
- [x] Immutable query versions; explicit approval; repeat-search detection, reuse, and fresh runs.
- [x] Europe PMC, PubMed, OpenAlex, Semantic Scholar and CORE search adapters with pagination, bounded retries, per-source rate limits, and background search jobs.
- [x] Cross-source consolidation by DOI/PMID/PMCID/arXiv ID; missing metadata filled from whichever source has it.
- [x] Full-text fallback chain across sources (XML, then PDFs located via Unpaywall, OpenAlex, Semantic Scholar, CORE, Crossref, arXiv), with PDF storage and best-effort text extraction.
- [x] SQLite persistence, interruption recovery, source snapshots, per-run discoveries, and append-only audit events.
- [x] Exact DOI/provider-ID consolidation; ambiguous-title review; related-report links and history-preserving merges.
- [x] Editable canonical display metadata with source values and correction history retained.
- [x] Separate title/abstract and full-text screening, versioned criteria, exclusions and concurrent-edit protection.
- [x] In-app PDF reader: open-access PDF retrieval from the PMC article dataset or provider-listed links, researcher uploads, source/license/SHA-256 provenance.
- [x] PMC full-text retrieval, authorized plain-text import, contextual dataset/code/supplement candidate extraction, and explicit URL checks.
- [x] `eyeris` reprocessing-feasibility assessment history.
- [x] EyeLink finder: PDF download, repository-link detection, repository file listings, remote ZIP directories and `.edf`/`.asc` header checks.
- [x] Repository discovery (OSF, Zenodo, Dryad, GitHub) with an associated-paper lookup for every inspected project, in this order: links the repository records, DOIs in its documentation, papers whose full text cites the project's DOI or URL (Europe PMC and OpenAlex, i.e. data-availability statements), and finally a title-and-author search. Citing papers that share an author are proposed as strong candidates; ones without a shared author may only reuse the data and are proposed as weak (at most three). A researcher confirms every link.
- [x] Filtered, paginated paper library; resource inventory; complete CSV/JSON/history export.
- [x] Optional hosted mode: proxy-authenticated usernames on every audit event (including background jobs) and screening decision; [EC2 + S3 deployment guide](docs/deploy-aws.md).
- [x] Automated workflow tests and a GitHub Actions test configuration.

## EyeLink finder

For each scanned paper Orchard:

1. **Downloads the PDF.** It tries, in order: a PDF URL you supply, Unpaywall (only if `ORCHARD_CONTACT_EMAIL` or `ORCHARD_UNPAYWALL_EMAIL` is set), PDF links in the Europe PMC record, and the Europe PMC PDF render. The PDF is saved in `data/pdfs/` and its text plus embedded link annotations are stored as full text. A login, cookie or bot-check page is recorded as a failed attempt, not a PDF. If a PMCID exists, PMC XML full text is also retrieved.
2. **Finds repository links** in the PDF, full text, abstract and stored resources: OSF (including `view_only` links and OSF DOIs), Zenodo, Figshare, Dryad, Dataverse, OpenNeuro and GitHub. Links in a data-availability context are checked first, up to 15 per paper. GIN, Mendeley Data and GitLab links are detected and marked *unsupported* for manual checking.
3. **Lists each repository through its public API** (OSF recursively, including components and add-on storage) and flags `.edf`, `.asc` (also `.gz`) files.
4. **Looks inside ZIP archives** without downloading them, by reading only the ZIP directory with HTTP byte ranges.
5. **Reads the first bytes** of a few candidates per repository. **EyeLink header ✓** means the file starts with SR Research's `SR_RESEARCH` header (EDF) or EDF2ASC header lines (ASC). `.edf` is also the European Data Format used for EEG/PSG; those files are labelled *EEG/PSG EDF, not EyeLink*.

Each scan stores a verdict: `eyelink_confirmed`, `eyelink_candidates`, `archives_unchecked`, `none_found`, `no_repository_links`, or `incomplete` (a repository failed or a limit was hit). Every step, link, the evidence passage that produced it, and every candidate file are kept and exported. A scan is capped at 400 requests and 15 minutes; each repository at 150 requests and 4 minutes.

Optional environment variables: `ORCHARD_CONTACT_EMAIL` or `ORCHARD_UNPAYWALL_EMAIL` (enables Unpaywall PDF lookup) and `ORCHARD_GITHUB_TOKEN` or `GITHUB_TOKEN` (raises GitHub's 60 requests/hour anonymous limit). Installing `pypdf` (`pip install pypdf`) improves PDF text extraction; without it a built-in reader handles common PDFs and always reads clickable link annotations.

## Methods & statistics extraction (pilot)

On the paper page, **Extract methods & statistics** sends one stored full text of an *approved* paper to Claude and saves the answer in Orchard. A paper counts as approved when its most recent paper-library screening decision is **Include**, or when it is a confirmed publication of a repository project whose current decision is **Include**. Someone starts each run by hand, one paper at a time; there are no batch or automatic runs.

Each run returns:

- **Methods:** verbatim quotes on how the pupil data were cleaned and processed (blinks and artifacts, interpolation, filtering, resampling, baseline correction, trial/participant exclusion, gaze and luminance, analysis windows, software), plus a checklist marking each topic *reported*, *partly reported*, *not reported* or *unclear*.
- **Results:** a table with one row per comparison: what was compared, the pupil measure, the finding, every number exactly as printed, and the quotes they come from. Gaps (e.g. statistics shown only in a figure) are listed separately.

Orchard then checks the answer against the text it sent. Each quote is marked *exact*, *matches after normalising* (spacing, case, curly quotes/dashes, line-break hyphens), *partial* or *not found*, with its position, the nearest heading and the surrounding text. Each reported number is checked against its row's quotes. Orchard corrects nothing; it flags mismatches for review. The prompt tells the model to flag missing or unreadable details instead of guessing, and warns it that tables extracted from PDFs may be garbled.

Every run stores the requested model, the model that answered, effort, input/output tokens, estimated cost (with the per-token prices used), the API request ID, the text's SHA-256, the approval it relied on, the raw output and the checks. Runs appear in the audit log and in exports (`extractions` table).

Setup: `pip install anthropic` (or `pip install '.[extraction]'`), then paste a Claude API key under **Project & criteria → Claude API key**. Orchard saves it to `.anthropic-api-key` in the data folder (owner-only permissions, never in the database, exports or backups) and shows only a masked form such as `sk-ant-…WXYZ` after that. Alternatively set `ANTHROPIC_API_KEY` before starting Orchard; a key saved in settings takes precedence. For the hosted server, see [docs/deploy-aws.md](docs/deploy-aws.md#methods--statistics-extraction-claude-api-key). Optional: `ORCHARD_EXTRACTION_MODEL` (default `claude-opus-5-5`) and `ORCHARD_EXTRACTION_EFFORT` (default `high`). The paper page also lets you pick the model (**Claude Opus 5.5**, the default, or **Claude Sonnet 5.5**) and **Medium** or **High** effort for a single run, to compare outputs and cost on the same text; the prompt, schema, request settings and checks are identical for every model and effort, each run shows its exact model ID, effort, tokens and estimated cost, the text selector defaults to the text the latest run used, and earlier runs are kept. The paper's full text goes to the Anthropic API, and only when someone presses the button.

## Copying project data to an S3 bucket

On a repository project page (repository discovery), **Copy all files to S3…** sends every downloadable file listed for that project to an Amazon S3 bucket. You can also tick individual files, choose **Review download…**, and pick the S3 bucket as the destination. Orchard shows the file count, total size, destination and any files it must skip (sign-in required, restricted, or inside an archive) before anything starts.

Each file is downloaded to a staging folder on the Orchard machine and checked against the repository's listed size and checksum. Only verified files are uploaded. The object key mirrors the repository path, e.g. `s3://BUCKET/repository-data/osf_ctd34/Experiment 1/Pupil_Data/pp02.asc`, and each object stores its SHA-256 as `x-amz-meta-sha256`. Uploads are signed with AWS Signature V4 including the SHA-256 of every part, so S3 rejects bytes that changed in transit. Files over 16 MB use multipart upload. An `orchard-manifest.json` describing the batch is uploaded next to the files. A failed or cancelled upload can be resumed without downloading the file again, and a file already in the bucket with the same SHA-256 is not uploaded twice. The staging copy is deleted once its upload succeeds, unless `ORCHARD_S3_KEEP_LOCAL=1`.

| Variable | Effect |
|---|---|
| `ORCHARD_S3_BUCKET` | Bucket name. The S3 button is inactive (it shows setup instructions) until this is set |
| `ORCHARD_S3_PREFIX` | Key prefix, default `repository-data/` |
| `ORCHARD_S3_REGION` | Bucket region. Defaults to `AWS_REGION`/`AWS_DEFAULT_REGION`, then the EC2 instance's region; a wrong guess is corrected from S3's redirect |
| `ORCHARD_S3_STORAGE_CLASS` | Optional, e.g. `INTELLIGENT_TIERING` or `STANDARD_IA` |
| `ORCHARD_S3_KEEP_LOCAL` | `1` keeps the local staging copy after upload |
| `ORCHARD_S3_ENDPOINT` | Optional S3-compatible endpoint (MinIO etc.), path-style |

Credentials come from the standard AWS sources, in this order: `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`(/`AWS_SESSION_TOKEN`), the shared credentials file (`~/.aws/credentials`, profile `AWS_PROFILE`), the ECS container role, then the EC2 instance role (IMDSv2). No AWS SDK is needed. The identity needs `s3:PutObject`, `s3:GetObject` and `s3:AbortMultipartUpload` on the bucket's objects. On the hosted setup in [docs/deploy-aws.md](docs/deploy-aws.md#copying-repository-data-to-s3), the instance role already has access.

The same check works without the app, on a PDF file, PDF URL, or repository link:

```bash
python3 -m orchard.eyelink paper.pdf
python3 -m orchard.eyelink https://osf.io/abcde/
```

## Data and privacy

The default database is **`data/orchard.sqlite3`**, relative to this project. It contains the imported document, extracted terms, query versions, raw provider records, full text, decisions and audit events. Article PDFs are stored beside it in **`data/pdfs/`**, named by SHA-256. It survives restarts. The SQLite WAL/SHM files may exist while the app runs.

Exports are downloaded to the location your browser chooses. They include the complete research workspace, including original documents and full text; review them before sharing. PDF files are not included in exports; only their source, license and SHA-256 are. Back up the entire `data` folder **after stopping the app**. Do not copy only the main SQLite file while writes are in progress.

Retrieved PDFs are stored in **`data/files/`**, named by SHA-256. Exports list them in `files.csv` but do not include the PDFs themselves.

`.gitignore` excludes `data/*`, exported files, databases, `.env`, caches, and credentials. `.env.example` is documentation only; the app does not automatically load it. Set variables in your shell before starting:

| Variable | Effect |
|---|---|
| `ORCHARD_CONTACT_EMAIL` | Enables Unpaywall; sent to OpenAlex, Crossref and NCBI as a courtesy contact |
| `ORCHARD_CORE_API_KEY` | Enables CORE search and lookup (free key) |
| `ORCHARD_OPENALEX_API_KEY` | Private OpenAlex budget; deep paging beyond 10,000 results |
| `ORCHARD_S2_API_KEY` | Avoids Semantic Scholar's frequently rate-limited shared pool |
| `ORCHARD_NCBI_API_KEY` | Faster PubMed requests |
| `ANTHROPIC_API_KEY` | Enables **Extract methods & statistics** on approved papers (also needs `pip install anthropic`). Optional if you paste the key under **Project & criteria**, which takes precedence |

Europe PMC, PubMed, OpenAlex, Semantic Scholar and Crossref work without any of these.

PDF text extraction uses [`pypdf`](https://pypi.org/project/pypdf/) if it is installed (`pip install pypdf`). Without it, a standard-library fallback reads only simple PDFs; publisher PDFs are still stored and downloadable, just without extracted text.

## Test

```bash
python3 -m unittest discover -s tests -v
```

Optional JavaScript syntax check (requires Node.js):

```bash
node --check orchard/static/app.js
```

Optional live API probe, which does not change the project:

```bash
python3 scripts/live_smoke.py
```

See [validation.md](docs/validation.md) for actual executed results and outstanding verification. Synthetic records exist only in isolated tests, never in the supplied live database.

## Structure

```text
orchard/
  __main__.py       CLI entry
  server.py         local HTTP API and static-file serving
  db.py             schema, transactions and audit helpers
  terms.py          document extraction and query construction
  providers.py      search/lookup adapters, query translation, retries, guarded HTTP
  pdftext.py        best-effort PDF text extraction
  service.py        search, ingestion, screening and exports
  eyelink.py        PDF reading, repository listings and EyeLink file detection
  extraction.py     methods & statistics extraction with Claude; quote and number checks
  downloads.py      verified, resumable repository-file downloads and manifests
  s3.py             standard-library S3 client (SigV4, AWS credential chain, multipart)
  static/           HTML, CSS and browser JavaScript
scripts/            source import and optional live API check
tests/              isolated synthetic workflow tests
docs/               architecture, API, limitations, validation and AWS deployment
data/               local research database (ignored by Git)
.github/workflows/  automated test configuration
```

## License

Orchard is released under the [MIT License](LICENSE).
