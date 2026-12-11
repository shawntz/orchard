# Known limits and next steps

This is a usable local foundation. It does not meet every acceptance criterion of the full original specification. The following are explicit unfinished areas, not hidden completion claims.

| Area | Current state / limitation | Next step |
|---|---|---|
| Live scholarly results | Europe PMC adapter implemented and fixture-tested; real request blocked in build environment | Run `scripts/live_smoke.py` and a small approved search from the user's network |
| Browser validation | HTTP routes and JS syntax verified; no browser executable available for visual/interaction QA | Exercise desktop/mobile views in a real browser; add Playwright E2E tests |
| Provider coverage | Europe PMC, PubMed, OpenAlex, Semantic Scholar, CORE search; Unpaywall, Crossref, arXiv lookup only. No Scopus/Web of Science/PsycINFO (subscription APIs) and no data-repository search | Add licensed databases if access is available; repository APIs |
| Query translation | One Europe PMC Boolean dialect; fielded terms run on Europe PMC only. Providers interpret phrases/stemming differently (OpenAlex searches full text where available), so hit counts are not comparable across sources | Per-provider field mapping with explicit review |
| Provider limits | Semantic Scholar's keyless pool often returns 429; OpenAlex without a key is limited to the first 10,000 results; PubMed esearch stops at 9,999; CORE needs a key | Configure keys; record per-provider coverage ceilings in runs |
| Input formats | UTF-8 text/Markdown and Europe PMC core JSON | Add validated PDF/DOCX/CSV/RIS/BibTeX imports |
| Extraction | Deterministic list/heading heuristics, no semantic model; unparsed text remains visible | Validate candidate groups and add broader parsers with provenance |
| Source terms | Original term occurrences immutable; selection/manual query editing supported; no concept-renaming editor | Add explicit term/concept revision UI |
| Methods & statistics extraction | Pilot: one approved paper at a time, from stored text only. Figures and images are not read, and tables extracted from PDFs may be garbled (the model is asked to flag these). Quote checks are string matching, so a matching quote can still be cited out of context. Cost is an estimate from a built-in price table | Validate against hand-coded papers; batch runs; per-item reviewer accept/reject |
| AI screening | Not implemented; no model configured | Optional evidence-cited recommendations, distinct from human decisions |
| Criteria | Versioned inclusion/exclusion text blocks, not individually identified criteria | Add structured criteria IDs and per-criterion decision evidence |
| Study mapping / PRISMA | Report records and actions available; study count unknown; no complete flow diagram | Model studies/reports and reconcile stage counts before rendering |
| Dataset discovery | Contextual URLs from retrieved text/metadata; EyeLink finder lists OSF, Zenodo, Figshare, Dryad, Dataverse, OpenNeuro and GitHub links for .edf/.asc files. No searching of repositories for datasets the paper does not link | Add repository search by title/DOI, license checks and GIN/Mendeley/GitLab listings |
| PDF retrieval | Open-access PDF links only; many publishers and Europe PMC's PDF render block automated downloads (403 or bot-check pages), which are recorded as failures | Supply the PDF URL manually, set `ORCHARD_CONTACT_EMAIL`, or rely on PMC XML full text |
| EyeLink detection | File names plus header bytes for up to 12 files per scan (2 per ZIP); RAR/7z/TAR archives are not opened; Dryad blocks anonymous downloads, so only its file names are checked | Optional full download and conversion checks |
| Resource metadata | Evidence and access status captured; no structured license/format/download manifest | Add those fields and maintain unknown vs verified states |
| Full text | Europe PMC XML or user-supplied authorized plain text; no PDF parsing or all-publisher retrieval | Expand legal retrieval routes and robust full-text extraction |
| PDF reader | Uses the browser's built-in PDF viewer. Automatic retrieval covers the PMC open-access/author-manuscript dataset and provider-listed links; Europe PMC and PMC website PDF links often return bot checks to non-browser clients. PDFs are not exported or text-extracted. | Add Unpaywall (needs a contact email) and publisher OA routes; optionally extract PDF text for resource discovery |
| Full text | Europe PMC XML, open-access PDFs located across sources, or user-supplied text. Many publisher PDF links return sign-in pages. Without `pypdf`, text is extracted only from simple PDFs; stored PDFs are not included in exports | Institutional proxy support; bundle PDFs in exports on request |
| XML | Entity/DOCTYPE declarations rejected; some valid article XML may therefore require manual import | Use hardened XML parsing if dependency availability permits |
| Link checks | Public URL and redirect checks; an access failure is not proof of a broken link | Distinguish provider outages, restrictions, HTTP errors and transient failures more granularly |
| Metadata | Rich fields preserved in raw JSON; canonical display exposes a subset | Normalize affiliations, retractions, controlled vocabulary and journal details |
| Large datasets | Paper list paginated; some inventories/export and duplicate-title scan load full sets | Add indexed duplicate candidate search, paginated inventories and streaming exports |
| Multiple users | Optional hosted mode: proxy-authenticated usernames recorded on every audit event and screening decision; stale screening protected; no roles, permissions or adjudication workflow | Add roles and reviewer-specific workflows only if needed |
| Merge correction | History retained but no unmerge UI | Add explicit reversible merge events |
| Database recovery | Resume interrupted searches; manual full-db backup; no JSON restore import | Add validated backup/restore and migration tooling |
| Query equivalence | Exact query fingerprints, no Boolean-expression equivalence parser | Safely canonicalize only well-understood syntax |
| Deployment | Single EC2 instance behind an authenticating nginx proxy, with Litestream/S3 backup ([deploy-aws.md](deploy-aws.md)); not yet exercised on a live AWS account; one process per database, no high availability | Validate the guide on a real instance; add a container image if needed |
| GitHub | Source archive and push commands provided; no repository write access | User pushes a new branch and reviews a PR |

No raw pupil datasets have been downloaded or reprocessed with eyeris. No reported findings have yet been rechecked. Those are downstream research activities, outside this search platform foundation.
