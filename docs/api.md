# Local API reference

Base URL: `http://127.0.0.1:8765/api`. Local Host/Origin checks apply; no CORS access. POST bodies must be JSON objects, at most 12 MB. Errors use `{"error":"…"}`: 400 validation, 404 missing record, 409 conflict. By default the application is local and single-user. In hosted mode (`--public-url` plus `--user-header`, see [deploy-aws.md](deploy-aws.md)), the public host/origin is also accepted, every request must carry the proxy-supplied username header (otherwise 401), and that username is stored as `actor` on each audit event and as the screening `reviewer`.

| Method / route | Body or query | Result |
|---|---|---|
| GET `/session` | — | `{"user": <signed-in username or null>, "authenticated": <hosted mode?>}` |
| GET `/version` | — | `{"version": "0.2.2", "commit": <full git SHA or null>, "commit_short": <7-char SHA or null>}`. Read once at server start, so it names the code the running process loaded. Shown in the bottom-left corner of the sidebar. |
| GET `/credentials` | — | `{"anthropic": {"configured", "source": "settings" \| "environment" \| null, "masked": "sk-ant-…WXYZ", "saved_in_settings", "environment_set"}}`. Never returns the key itself |
| POST `/credentials/anthropic` | `key` | Save the Claude API key to `.anthropic-api-key` in the data folder (mode 600; not in the database). Takes precedence over `ANTHROPIC_API_KEY`. 400 if it is not a plausible key. Returns the masked status; audited as `api_key_saved` without the key |
| POST `/credentials/anthropic/clear` | — | Delete the saved key (falls back to `ANTHROPIC_API_KEY` if set). Audited as `api_key_removed` |
| GET `/overview` | — | Project, current criteria, actual DB counts, recent runs and `providers` (search/lookup role, configured state, note) |
| POST `/project` | `name`, `question` | Save project wording with audit history |
| GET `/documents` | — | Imported document metadata |
| POST `/documents` | `name`, `text` | Import ID or exact-content reuse |
| GET `/documents/{id}` | — | Original text, concepts, terms, source lines and unparsed lines |
| GET `/queries` | — | All immutable versions |
| POST `/queries` | `label`, `query`, optional `term_ids`, `document_id`, `parent_id`, `approved`, `rationale` | New query version |
| POST `/generate` | `term_groups` (array of term-ID arrays), `document_id`, `label` | Unapproved draft |
| POST `/search` | `query_id`, `action` (`new`, `reuse`, `refresh`), `max_records` (1–5000, per source), optional `providers` (array; default all configured) | `runs` (one per provider), `run` (first), `reused` flag. `new` conflicts if any selected source already ran the identical search; `reuse` requires all of them to have |
| GET `/runs` | — | Search/import histories |
| POST `/resume` | `id` | Queue incomplete provider run from its checkpoint |
| POST `/records` | `name`, `records` (core response or array) | Explicit manual-import run |
| GET `/papers` | `q`, `page`, `status`, `year`, `source`, `resource_kind` | `items`, `total`, `page`, `pages`; 25/page |
| GET `/papers/{id}` | — | Citation, raw sources, discoveries, resources, decisions, assessments |
| POST `/metadata` | `id`, `fields` (`title`, `abstract`, `authors`, `year`, `publication_type`) | Corrected display record; raw sources unchanged |
| POST `/criteria` | `inclusion`, `exclusion` | New criteria-version ID |
| POST `/screen` | `id`, `stage`, `decision`, `reason`, `notes`, `reviewer`, `revision`, optional `criteria_id` | Updated paper; stale version yields 409 |
| POST `/assess` | `id`, `fields` | New Eyeris feasibility assessment |
| GET `/duplicates` | — | Candidate pairs with comparison metadata |
| POST `/duplicates` | `id`, `action` (`merge`, `distinct`, `related`), `reason` | Resolution; canonical ID |
| POST `/fulltext` | `id`, `text`, `origin` | Store authorized text and extract candidate resources |
| POST `/fetch-fulltext` | `id` | Attempt PMC XML retrieval; failures logged |
| POST `/fetch-pdf` | `id` | Retrieve an open-access PDF (PMC article dataset, then provider-listed PDF links); `{pdf, reused}`; failures logged |
| POST `/papers/{id}/pdf` | Raw PDF body, `Content-Type: application/pdf`, ≤60 MB; query `name` | Store an uploaded PDF; `{pdf, reused}` |
| GET `/pdfs/{id}` | — | Stored PDF, served inline for the reader |
| POST `/fetch-fulltext` | `id` | Try every source until XML or a PDF is retrieved. Returns the paper with `retrieval` (`source`, `url`, `format`, `text_extracted`, `attempts`); 400 with a per-source summary if all fail |
| GET `/files/{id}` | — | Download a PDF stored by the earlier multi-source branch (`files` table). New PDFs use `/pdfs/{id}` |
| GET `/resources` | — | Resource inventory with evidence and status |
| POST `/resource` | `id`, `action` (`verify`, `confirm`, `reject`), `note` | Resource status; confirm/reject require notes |
| POST `/extract` | `id`, optional `fulltext_id` (default: the paper's longest stored text), optional `model` (`claude-opus-5-5` or `claude-sonnet-5-5`, or the server default if it is another model; default: the server default, see `config.models`), optional `effort` (`medium` or `high`, or the server default if it is another level; default: the server default, see `config.efforts`) | Queue a methods & statistics extraction for one approved paper. 400 if the paper is not approved (latest screening decision `include`, or an included repository project), has no usable full text, or the server lacks a Claude API key (settings or `ANTHROPIC_API_KEY`) or the SDK, or `model`/`effort` is not offered; 409 if one is already running for the paper. Returns the run |
| GET `/extractions/{id}` | — | One run: `status` (`queued`, `running`, `completed`, `failed`, `interrupted`), `model`, `served_model`, `effort`, token counts, `cost_usd`, `pricing`, `request_id`, `approval`, `result` (model output), `checks` (per-quote match status, offsets, heading and context; per-number status) and `summary`. `GET /papers/{id}` includes `extraction` with approval, texts, configuration and the 10 latest runs |
| POST `/eyelink-scan` | `id`, optional `pdf_url` | Queue an EyeLink scan for one paper; 409 if one is already running |
| POST `/eyelink-scan-all` | `scope` (`unscanned`, `included`, `all`), optional `limit` (1–1000) | `queued` count |
| GET `/eyelink` | — | Scans, newest first, with paper title, verdict and counts |
| GET `/eyelink/{id}` | — | Scan steps, repository checks, evidence, and `.edf`/`.asc`/archive rows |
| GET `/audit` | `page`, `q` | Newest-first events, 100/page; `q` matches event, record ID or `actor` username |
| GET `/export` | optional `format=json` | ZIP (CSV + JSON + report), or JSON |
| POST `/discovery/download-plan` | `project_id`, `file_ids` (array, or `"all"` for every file listed in the project's current inventory), optional `target` (`local` default, or `s3`) | Files, skipped files with reasons, total size and destination (`s3://…` for `s3`). 400 if `s3` is requested but `ORCHARD_S3_BUCKET` is unset |
| POST `/discovery/download` | Same as the plan, plus `reviewer`, `confirm_large` | Queues the batch. For `s3`, each verified file is uploaded and the manifest is written to the bucket. Items carry `uploaded` (timestamp) and `upload_detail` |
| POST `/discovery/download-action` | `batch_id`, `action` (`cancel`, `resume`) | Resume re-uploads verified staged files without downloading them again |

Title/abstract decisions: `include`, `exclude`, `uncertain`, `needs_information`.
Full-text decisions: `include`, `exclude`, `uncertain`, `awaiting_fulltext`, `inaccessible`.
`include` at title/abstract means advance to full-text review, not final study inclusion.

EyeLink verdicts: `eyelink_confirmed`, `eyelink_candidates`, `archives_unchecked`, `none_found`, `no_repository_links`, `incomplete`. File headers: `eyelink`, `european_data_format`, `unrecognized`, `not_probed`, `probe_failed`, `git_lfs_pointer`, `git_annex_pointer`; archives: `listed`, `not_inspected`, `inspect_failed`.

Feasibility keys: `target_finding`, `dataset_identity`, `data_level`, `timing_metadata`, `acquisition`, `original_workflow`, `confounds`, `reuse_feasibility`.

POST operations that return no additional payload respond `{"ok":true}`. Exports include complete raw source material; audit export creation is recorded.
