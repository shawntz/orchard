"""Research workflow independent of HTTP and UI."""
import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import contextvars
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from html import unescape
from pathlib import Path
from urllib.parse import urlsplit
from . import __version__, pdftext
from .db import ACTOR, Database, SCHEMA_VERSION, now, uid, dump, audit
from .terms import parse_document, normalize, build_query
from .providers import NORMALIZERS, PDF_LIMIT, PMCCloud, Transport, build_providers, is_pdf, normalize_epmc, pmcid_normalize, require_portable
from .repository_sweep import RepositorySweep, DEFAULT_TERMS, classify
from . import discovery
from . import eyelink
from . import extraction


class Conflict(ValueError):
    pass


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def doi_normalize(doi):
    if not isinstance(doi, str):
        return None
    value = re.sub(r'^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)', '', doi.strip(), flags=re.I).lower()
    return value if re.fullmatch(r'10\.\d{4,9}/\S+', value) else None


def arxiv_normalize(value):
    if not isinstance(value, str) or not value.strip():
        return None
    return re.sub(r'v\d+$', '', re.sub(r'^arxiv:\s*', '', value.strip(), flags=re.I)).lower()


def plain(text):
    return unescape(re.sub(r'<[^>]+>', ' ', text or '')).strip()


def title_key(value):
    return re.sub(r'[^\w]+', ' ', normalize(plain(value))).strip()


REPOS = ('osf.io', 'zenodo.org', 'datadryad.org', 'figshare.com', 'openneuro.org', 'github.com',
         'gitlab.com', 'data.mendeley.com', 'dataverse.harvard.edu', 'gin.g-node.org')
SCAN_SCOPES = ('unscanned', 'all', 'included')
MAX_REPOSITORIES = 15
DATA_CONTEXT = re.compile(r'\b(data|dataset|datasets|available|availability|deposited|repository|raw|eye[- ]?tracking|eyelink|pupil)', re.I)
FIELDS = ('target_finding', 'dataset_identity', 'data_level', 'timing_metadata', 'acquisition',
          'original_workflow', 'confounds', 'reuse_feasibility')


class Service:
    def __init__(self, path, provider=None, transport=None, pdf_source=None, providers=None, locators=None):
        self.db = Database(path)
        discovery.setup(self)
        with self.db.connect() as c:
            c.execute("UPDATE discovery_jobs SET status='interrupted',error='Orchard stopped; rerun this search.' WHERE status IN ('queued','searching','reading_documentation')")
        # Legacy folder for PDFs stored by the unmerged multi-source branch; new PDFs use data/pdfs.
        self.files = Path(path).parent / 'files'
        if provider is None and providers is None:
            providers, default_locators = build_providers()
            locators = default_locators if locators is None else locators
        # Search providers by name; locators are consulted in order when retrieving full text.
        self.providers = providers or {getattr(provider, 'name', 'europepmc'): provider}
        self.provider = provider or self.providers.get('europepmc') or next(iter(self.providers.values()))
        self.locators = locators or []
        # Shared, rate-limited client for PDFs and repository APIs.
        self.web = transport or getattr(self.provider, 'transport', None) or Transport()
        self.pdf_source = pdf_source or PMCCloud(self.web)
        self.pdf_dir = Path(path).parent / 'pdfs'
        # Article downloads (PDF fallbacks); tests replace this with a stub.
        self.fetcher = self.web
        self.scan_lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='orchard')
        self.jobs = set()
        self.jobs_lock = threading.Lock()
        self.search_lock = threading.Lock()
        self.extraction_lock = threading.Lock()
        # Anthropic client for methods & statistics extraction; None builds one from the environment.
        self.claude_client = None
        extraction.setup(self)
        with self.db.connect() as c:
            for row in c.execute("SELECT id FROM runs WHERE status IN ('queued','running')").fetchall():
                c.execute("UPDATE runs SET status='interrupted',error='Application stopped during search; resume explicitly.' WHERE id=?", (row['id'],))
                audit(c, 'search_interrupted', row['id'], actor='system')
            for row in c.execute("SELECT id FROM eyelink_scans WHERE status IN ('queued','running')").fetchall():
                c.execute("UPDATE eyelink_scans SET status='interrupted',error='Application stopped during the scan; start a new scan.' WHERE id=?", (row['id'],))
                audit(c, 'eyelink_scan_interrupted', row['id'], actor='system')

    def close(self):
        self.pool.shutdown(wait=True)
        if hasattr(self, 'discovery_pool'):
            self.discovery_pool.shutdown(wait=True)

    def spawn(self, fn):
        """Run fn on the worker pool, attributing its audit events to the requesting user."""
        return self.pool.submit(contextvars.copy_context().run, fn)

    def require(self, table, id):
        if table not in ('documents', 'papers', 'queries', 'runs', 'duplicates', 'resources', 'pdfs', 'eyelink_scans'):
            raise ValueError('Invalid entity')
        row = self.db.one(f'SELECT * FROM {table} WHERE id=?', (id,))
        if not row:
            raise KeyError('Record not found.')
        return row

    def set_project(self, name, question):
        if not name.strip():
            raise ValueError('Project name is required.')
        with self.db.connect() as c:
            previous = dict(c.execute('SELECT * FROM project').fetchone())
            c.execute('UPDATE project SET name=?,question=? WHERE id=1', (name.strip(), question.strip() or None))
            audit(c, 'project_updated', '1', {'before': previous, 'name': name, 'question': question})

    def import_document(self, name, text):
        groups, unparsed = parse_document(text)
        old = self.db.one('SELECT id FROM documents WHERE sha256=?', (digest(text),))
        if old:
            return {'id': old['id'], 'reused': True}
        id = uid()
        with self.db.connect() as c:
            c.execute('INSERT INTO documents VALUES(?,?,?,?,?)', (id, name[:200], text, digest(text), now()))
            for group in groups:
                cid = uid()
                c.execute('INSERT INTO concepts VALUES(?,?,?)', (cid, id, group['label']))
                for term in group['terms']:
                    c.execute('INSERT INTO terms VALUES(?,?,?,?,?,?)', (uid(), cid, term['original'], term['normalized'], term['line'], term['reason']))
            audit(c, 'document_imported', id, {'name': name, 'sha256': digest(text), 'groups': len(groups), 'unparsed_lines': len(unparsed)})
        return {'id': id, 'reused': False}

    def document(self, id):
        doc = self.require('documents', id)
        doc['concepts'] = self.db.rows('SELECT * FROM concepts WHERE document_id=?', (id,))
        for concept in doc['concepts']:
            concept['terms'] = self.db.rows('SELECT * FROM terms WHERE concept_id=? ORDER BY line,rowid', (concept['id'],))
        _, doc['unparsed'] = parse_document(doc['content'])
        return doc

    def save_query(self, label, query, term_ids=None, document_id=None, parent_id=None, approved=False, rationale='Researcher-authored query'):
        if not isinstance(query, str) or not query.strip() or len(query) > 6000:
            raise ValueError('Query must contain 1–6,000 characters.')
        if document_id:
            self.require('documents', document_id)
        if parent_id:
            self.require('queries', parent_id)
        term_ids = term_ids or []
        for tid in term_ids:
            if not self.db.one('SELECT id FROM terms WHERE id=?', (tid,)):
                raise ValueError('Unknown source term.')
        id = uid()
        with self.db.connect() as c:
            c.execute('INSERT INTO queries VALUES(?,?,?,?,?,?,?,?,?,?)', (id, parent_id, document_id, label[:160] or 'Search', query.strip(), self.provider.name, dump(term_ids), rationale, int(approved), now()))
            audit(c, 'query_approved' if approved else 'query_drafted', id, {'parent_id': parent_id, 'term_ids': term_ids})
        return self.require('queries', id)

    def generate_query(self, term_groups, document_id, label):
        groups, all_ids = [], []
        for group in term_groups:
            originals = []
            for tid in group:
                term = self.db.one('SELECT t.* FROM terms t JOIN concepts c ON c.id=t.concept_id WHERE t.id=? AND c.document_id=?', (tid, document_id))
                if not term:
                    raise ValueError('Term is not in this document.')
                originals.append(term['original'])
                all_ids.append(tid)
            groups.append(originals)
        query = build_query(groups)
        return self.save_query(label, query, all_ids, document_id, rationale='OR within selected source groups; AND between groups. No date, human-only, open-data, or exclusion filters added automatically.')

    def provider_label(self, name):
        return getattr(self.providers.get(name), 'label', name)

    def search(self, query_id, action='new', max_records=300, background=True, providers=None):
        with self.search_lock:
            return self._search(query_id, action, max_records, background, providers)

    def _search(self, query_id, action='new', max_records=300, background=True, providers=None):
        q = self.require('queries', query_id)
        if not q['approved']:
            raise ValueError('Review and approve a query version before searching.')
        if action not in ('new', 'refresh', 'reuse') or not isinstance(max_records, int) or not 1 <= max_records <= 5000:
            raise ValueError('Choose a valid action and a retrieval cap from 1 to 5,000.')
        names = providers if providers is not None else [n for n, p in self.providers.items() if getattr(p, 'configured', True)]
        if not isinstance(names, list) or not names or len(set(names)) != len(names) or any(n not in self.providers for n in names):
            raise ValueError('Choose one or more available search providers.')
        plans = []
        for name in names:
            provider = self.providers[name]
            if not getattr(provider, 'configured', True):
                raise ValueError(f'{self.provider_label(name)} is not configured. {getattr(provider, "note", "")}')
            if name != 'europepmc':
                require_portable(q['query'], self.provider_label(name))
            parameters = {'max_records_per_attempt': max_records, 'adapter_version': provider.version}
            if name == 'europepmc':
                parameters['resultType'] = 'core'
            # Each provider is a separate run; do not reorder Boolean expressions or change spaces inside quoted phrases.
            fingerprint = digest(dump({'provider': name, 'query': q['query'].strip(), 'parameters': parameters}))
            prior = self.db.one('SELECT * FROM runs WHERE fingerprint=? ORDER BY rowid DESC LIMIT 1', (fingerprint,))
            plans.append((name, parameters, fingerprint, prior))
        missing = [self.provider_label(n) for n, _, _, prior in plans if not prior]
        existing = [self.provider_label(n) for n, _, _, prior in plans if prior]
        if action == 'reuse':
            if missing:
                raise Conflict('No identical prior search exists for ' + ', '.join(missing) + '. Choose Run search to create one.')
            runs = [prior for *_, prior in plans]
            return {'run': runs[0], 'runs': runs, 'reused': True}
        if action == 'new' and existing:
            raise Conflict('An identical search exists for ' + ', '.join(existing) + '. Choose reuse or refresh explicitly, or deselect those sources.')
        batch, ids = uid(), []
        with self.db.connect() as c:
            for name, parameters, fingerprint, prior in plans:
                id = uid()
                c.execute('INSERT INTO runs(id,query_id,query,provider,fingerprint,parameters,status,created,cursor,refresh_of,batch_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)', (id, q['id'], q['query'], name, fingerprint, dump(parameters), 'queued', now(), '*', prior['id'] if prior else None, batch))
                audit(c, 'search_queued', id, {'query_id': q['id'], 'action': action, 'parameters': parameters, 'provider': name, 'batch_id': batch})
                ids.append(id)
        for id in ids:
            if background:
                self.submit(id)
            else:
                self.execute(id)
        runs = [self.require('runs', id) for id in ids]
        return {'run': runs[0], 'runs': runs, 'reused': False}

    def submit(self, id, target=None):
        with self.jobs_lock:
            if id in self.jobs:
                raise Conflict('This search is already running.')
            self.jobs.add(id)
        def job():
            try:
                (target or self.execute)(id)
            finally:
                with self.jobs_lock:
                    self.jobs.discard(id)
        self.spawn(job)

    def resume(self, id):
        run = self.require('runs', id)
        if run['status'] not in ('failed', 'partial', 'interrupted') or run['provider'] not in self.providers:
            raise Conflict('Only incomplete provider searches can be resumed.')
        with self.db.connect() as c:
            c.execute("UPDATE runs SET status='queued',error=NULL WHERE id=?", (id,))
            audit(c, 'search_resume_requested', id, {'cursor': run['cursor']})
        self.submit(id)
        return self.require('runs', id)

    def request_event(self, id, detail):
        with self.db.connect() as c:
            audit(c, 'provider_request_error', id, detail)

    def execute(self, id):
        run = self.require('runs', id)
        params = json.loads(run['parameters'])
        upper = run['retrieved'] + params['max_records_per_attempt']
        cursor, seen = run['cursor'] or '*', set()
        try:
            with self.db.connect() as c:
                c.execute("UPDATE runs SET status='running',error=NULL,finished=NULL WHERE id=?", (id,))
                audit(c, 'search_started', id, {'cursor': cursor})
            provider = self.providers.get(run['provider'])
            if not provider:
                raise ValueError('Provider is not available in this version: ' + run['provider'])
            while True:
                count = self.db.one('SELECT COUNT(*) n FROM discoveries WHERE run_id=?', (id,))['n']
                page = provider.page(run['query'], cursor, min(100, upper-count), lambda d:self.request_event(id, d))
                with self.db.connect() as c:
                    audit(c, 'provider_page_received', id, {'cursor': cursor, 'records': len(page.records), 'hit_count': page.total, 'next_cursor': page.cursor})
                    c.execute('UPDATE runs SET total=? WHERE id=?', (page.total, id))
                for raw in page.records:
                    self.ingest(id, raw, run['provider'])
                count = self.db.one('SELECT COUNT(*) n FROM discoveries WHERE run_id=?', (id,))['n']
                complete = count >= page.total
                with self.db.connect() as c:
                    c.execute('UPDATE runs SET cursor=?,retrieved=? WHERE id=?', (page.cursor or cursor, count, id))
                if complete:
                    self.finish(id, 'completed')
                    return
                if not page.records or not page.cursor or page.cursor in seen or page.cursor == cursor:
                    self.finish(id, 'partial', 'Provider pagination ended before its reported hit count; coverage is incomplete.')
                    return
                if count >= upper:
                    self.finish(id, 'partial', 'Retrieval cap reached. Resume to retrieve another batch; the full result set has not been collected.')
                    return
                seen.add(cursor)
                cursor = page.cursor
        except Exception as exc:
            count = self.db.one('SELECT COUNT(*) n FROM discoveries WHERE run_id=?', (id,))['n']
            self.finish(id, 'partial' if count else 'failed', f'{type(exc).__name__}: {exc}')

    def finish(self, id, status, error=None):
        with self.db.connect() as c:
            count = c.execute('SELECT COUNT(*) FROM discoveries WHERE run_id=?', (id,)).fetchone()[0]
            c.execute('UPDATE runs SET status=?,error=?,finished=?,retrieved=? WHERE id=?', (status, error, now(), count, id))
            audit(c, 'search_' + status, id, {'retrieved': count, 'error': error})

    def ingest(self, run_id, raw, provider='europepmc'):
        # Manual imports are Europe PMC core records; every provider's identifiers share one identity space.
        try:
            norm = NORMALIZERS.get(provider, normalize_epmc)(raw)
        except Exception as exc:
            with self.db.connect() as c:
                audit(c, 'provider_record_rejected', run_id, {'raw': raw, 'error': str(exc), 'provider': provider})
            raise
        norm['doi'] = doi_normalize(norm['doi'])
        norm['pmcid'] = pmcid_normalize(norm.get('pmcid'))
        norm['arxiv'] = arxiv_normalize(norm.get('arxiv'))
        for key in ('title', 'abstract', 'authors', 'year', 'publication_type'):
            if norm[key] is not None and not isinstance(norm[key], str):
                raise ValueError('Invalid metadata type: ' + key)
        ids = [(provider, norm['source_id'])]
        for key in ('doi', 'pmid', 'pmcid', 'arxiv'):
            if norm.get(key):
                ids.append((key, str(norm[key])))
        raw_json = dump(raw)
        with self.db.connect() as c:
            previous = c.execute('SELECT * FROM source_records WHERE provider=? AND source_id=? AND sha256=?', (provider, norm['source_id'], digest(raw_json))).fetchone()
            if previous:
                pid, sid = previous['paper_id'], previous['id']
            else:
                matches = set()
                for kind, value in ids:
                    match = c.execute('SELECT paper_id FROM identifiers WHERE kind=? AND value=?', (kind, value)).fetchone()
                    if match:
                        matches.add(match['paper_id'])
                pid = next(iter(matches)) if len(matches) == 1 else uid()
                if len(matches) != 1:
                    c.execute('INSERT INTO papers(id,title,abstract,authors,year,doi,publication_type,created) VALUES(?,?,?,?,?,?,?,?)', (pid, norm['title'], norm['abstract'], norm['authors'], norm['year'], norm['doi'], norm['publication_type'], now()))
                    key = title_key(norm['title'])
                    for other in c.execute('SELECT * FROM papers WHERE id<>? AND merged_into IS NULL', (pid,)).fetchall():
                        other_key = title_key(other['title'])
                        similarity = SequenceMatcher(None, key, other_key).ratio() if key and other_key else 0
                        if other['id'] in matches or (len(key) > 12 and similarity >= 0.88):
                            reason = 'Conflicting strong identifiers' if other['id'] in matches else f'Title similarity {similarity:.2f}; year {norm["year"]!r}/{other["year"]!r}; human review required'
                            a, b = sorted((pid, other['id']))
                            c.execute('INSERT OR IGNORE INTO duplicates VALUES(?,?,?,?,?,?)', (uid(), a, b, reason, 'pending', now()))
                    audit(c, 'paper_created', pid, {'source_id': norm['source_id'], 'provider': provider})
                else:
                    # First non-missing source value wins; every conflicting value remains in raw records.
                    for field in ('title', 'abstract', 'authors', 'year', 'doi', 'publication_type'):
                        c.execute(f'UPDATE papers SET {field}=COALESCE({field},?) WHERE id=?', (norm[field], pid))
                for kind, value in ids:
                    c.execute('INSERT OR IGNORE INTO identifiers VALUES(?,?,?)', (kind, value, pid))
                sid = uid()
                c.execute('INSERT INTO source_records VALUES(?,?,?,?,?,?,?)', (sid, provider, norm['source_id'], pid, raw_json, digest(raw_json), now()))
                audit(c, 'source_record_stored', sid, {'paper_id': pid, 'sha256': digest(raw_json), 'provider': provider})
                origin = provider + ' metadata'
                if norm['doi']:
                    self.add_resource(c, pid, 'landing', 'https://doi.org/' + norm['doi'], 'DOI from provider metadata', origin)
                if norm['pmcid']:
                    self.add_resource(c, pid, 'fulltext', 'https://europepmc.org/articles/' + norm['pmcid'], 'PMCID from provider; access not yet checked', origin)
                if norm['arxiv']:
                    self.add_resource(c, pid, 'pdf', 'https://arxiv.org/pdf/' + norm['arxiv'], 'arXiv identifier from provider; access not yet checked', origin)
                for item in norm['links']:
                    self.add_resource(c, pid, item['kind'], item['url'], item['evidence'], origin)
                self.extract_resources(c, pid, plain(norm['abstract']), 'abstract')
            c.execute('INSERT OR IGNORE INTO discoveries VALUES(?,?,?)', (run_id, sid, now()))
            return pid

    def import_records(self, name, payload):
        records = payload.get('resultList', {}).get('result') if isinstance(payload, dict) else payload
        if not isinstance(records, list) or not records or len(records) > 5000:
            raise ValueError('Import 1–5,000 Europe PMC core records as an array or a REST response.')
        id = uid()
        with self.db.connect() as c:
            c.execute('INSERT INTO runs(id,query,provider,fingerprint,parameters,status,created) VALUES(?,?,?,?,?,?,?)', (id, 'Manual import: ' + name[:160], 'manual-import', digest(dump(records)), dump({'name': name, 'expected_records': len(records)}), 'running', now()))
            audit(c, 'records_import_started', id, {'name': name, 'count': len(records)})
        try:
            for record in records:
                self.ingest(id, record)
            self.finish(id, 'completed')
        except Exception as exc:
            self.finish(id, 'partial', str(exc))
        return self.require('runs', id)

    def add_resource(self, c, pid, kind, url, evidence, origin):
        if url and (not isinstance(url, str) or urlsplit(url).scheme not in ('https','http')):
            return
        c.execute('INSERT OR IGNORE INTO resources(id,paper_id,kind,url,repository,evidence,origin,created) VALUES(?,?,?,?,?,?,?,?)', (uid(), pid, kind, url, urlsplit(url).hostname if url else None, evidence[:8000], origin, now()))

    def extract_resources(self, c, pid, text, origin):
        for line in text.splitlines():
            if re.search(r'data.{0,100}(?:upon|on) (?:reasonable )?request', line, re.I):
                self.add_resource(c, pid, 'data_statement', '', line, origin)
                c.execute("UPDATE resources SET status='upon_request' WHERE paper_id=? AND kind='data_statement' AND url=''", (pid,))
            for match in re.finditer(r'https?://[^\s<>"\]\}]+', line):
                url = match.group(0).rstrip('.,;)')
                context = line[max(0,match.start()-250):match.end()+250]
                host = urlsplit(url).hostname or ''
                recognized = any(host == r or host.endswith('.'+r) for r in REPOS)
                is_data = bool(re.search(r'\b(data|dataset|datasets|code|scripts|supplement|supplementary|materials|preregistration|protocol)\b', context, re.I))
                if not is_data:
                    continue
                kind = 'code' if re.search(r'\b(code|scripts)\b', context, re.I) else 'dataset'
                if re.search(r'\b(preregistration|protocol)\b', context, re.I):
                    kind = 'protocol'
                elif 'supplement' in context.lower():
                    kind = 'supplement'
                self.add_resource(c, pid, kind, url, context, origin + ('; repository recognized' if recognized else '; context candidate'))

    def paper_ids(self, id):
        self.require('papers', id)
        return [r['id'] for r in self.db.rows('WITH RECURSIVE family(id) AS (SELECT ? UNION ALL SELECT p.id FROM papers p JOIN family f ON p.merged_into=f.id) SELECT id FROM family', (id,))]

    def paper(self, id):
        paper = self.require('papers', id)
        ids = self.paper_ids(id)
        marks = ','.join('?' for _ in ids)
        for key, table in [('sources','source_records'),('resources','resources'),('decisions','decisions'),('assessments','assessments'),('fulltexts','fulltexts'),('pdfs','pdfs'),('files','files')]:
            paper[key] = self.db.rows(f'SELECT * FROM {table} WHERE paper_id IN ({marks}) ORDER BY rowid DESC', ids)
        paper['discoveries'] = self.db.rows(f'SELECT d.*,r.query,r.provider,r.status FROM discoveries d JOIN source_records s ON s.id=d.source_record_id JOIN runs r ON r.id=d.run_id WHERE s.paper_id IN ({marks})', ids)
        paper['identifiers'] = self.db.rows(f'SELECT * FROM identifiers WHERE paper_id IN ({marks})', ids)
        paper['relationships'] = self.db.rows(f'SELECT * FROM relationships WHERE a IN ({marks}) OR b IN ({marks})', ids+ids)
        paper['eyelink_scans'] = [self.eyelink_scan(r['id']) for r in self.db.rows(f'SELECT id FROM eyelink_scans WHERE paper_id IN ({marks}) ORDER BY rowid DESC LIMIT 3', ids)]
        paper['extraction'] = extraction.overview(self, id, paper['fulltexts'])
        paper['repository_projects'] = self.db.rows(f"SELECT p.id,p.title,p.repository,p.url,l.status,l.relation FROM project_papers l JOIN sweep_projects p ON p.id=l.project_id WHERE l.paper_id IN ({marks}) ORDER BY l.rowid", ids)
        return paper

    def save_criteria(self, inclusion, exclusion):
        if not inclusion.strip() and not exclusion.strip():
            raise ValueError('Enter your eligibility criteria before screening.')
        id = uid()
        with self.db.connect() as c:
            c.execute('INSERT INTO criteria VALUES(?,?,?,?)', (id, inclusion.strip(), exclusion.strip(), now()))
            audit(c, 'criteria_version_created', id)
        return {'id': id}

    def screen(self, id, stage, decision, reason='', notes='', reviewer='Local researcher', revision=0, criteria_id=None):
        allowed = {'title_abstract': {'include','exclude','uncertain','needs_information'}, 'fulltext': {'include','exclude','uncertain','awaiting_fulltext','inaccessible'}}
        if stage not in allowed or decision not in allowed[stage]:
            raise ValueError('Invalid screening stage or decision.')
        if decision == 'exclude' and not reason.strip():
            raise ValueError('An exclusion reason is required.')
        # A signed-in username cannot be overridden by the submitted reviewer field.
        reviewer = ACTOR.get() or reviewer
        if not reviewer.strip():
            raise ValueError('Reviewer name is required.')
        self.require('papers', id)
        with self.db.connect() as c:
            criteria = c.execute('SELECT id FROM criteria ORDER BY rowid DESC LIMIT 1').fetchone()
            if not criteria:
                raise ValueError('Configure eligibility criteria before screening.')
            if criteria_id and criteria_id != criteria['id']:
                raise Conflict('Eligibility criteria changed. Reload and review them before saving.')
            if c.execute('UPDATE papers SET revision=revision+1 WHERE id=? AND revision=? AND merged_into IS NULL', (id, revision)).rowcount != 1:
                raise Conflict('Paper changed in another view. Reload before saving.')
            did = uid()
            c.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?,?)', (did, id, stage, decision, reason.strip(), notes, reviewer, criteria['id'], now()))
            audit(c, 'screening_decision_saved', id, {'decision_id': did, 'stage': stage, 'decision': decision, 'criteria_id': criteria['id']})
        return self.paper(id)

    def assess(self, id, fields):
        self.require('papers', id)
        clean = {k:str(v)[:8000] for k,v in fields.items() if k in FIELDS}
        with self.db.connect() as c:
            aid=uid()
            c.execute('INSERT INTO assessments VALUES(?,?,?,?)', (aid,id,dump(clean),now()))
            audit(c,'feasibility_assessment_saved',id,{'assessment_id':aid})
        return {'id':aid}

    def update_metadata(self, id, fields):
        before = self.require('papers', id)
        allowed = ('title','abstract','authors','year','publication_type')
        with self.db.connect() as c:
            for key,value in fields.items():
                if key in allowed:
                    c.execute(f'UPDATE papers SET {key}=?, revision=revision+1 WHERE id=?', (str(value) or None,id))
            audit(c,'metadata_corrected',id,{'before':before,'changes':{k:v for k,v in fields.items() if k in allowed}})
        return self.paper(id)

    def resolve_duplicate(self, id, action, reason):
        pair = self.require('duplicates', id)
        if pair['status'] != 'pending' or action not in ('merge','distinct','related') or not reason.strip():
            raise ValueError('Choose merge, distinct, or related and explain the decision.')
        a,b = pair['a'],pair['b']
        with self.db.connect() as c:
            if any(c.execute('SELECT merged_into FROM papers WHERE id=?',(p,)).fetchone()[0] for p in (a,b)):
                raise Conflict('One record was already merged; refresh the queue.')
            if action == 'merge':
                c.execute('UPDATE papers SET merged_into=?,revision=revision+1 WHERE id=?',(a,b))
                c.execute('UPDATE papers SET revision=revision+1 WHERE id=?',(a,))
                c.execute('UPDATE identifiers SET paper_id=? WHERE paper_id=?',(a,b))
                # Raw records and decisions stay attached to their original IDs; family queries preserve their history.
                c.execute("UPDATE duplicates SET status='superseded' WHERE status='pending' AND (a=? OR b=?)",(b,b))
            c.execute('UPDATE duplicates SET status=? WHERE id=?',(action,id))
            c.execute('INSERT INTO relationships VALUES(?,?,?,?,?,?)',(uid(),a,b,action,reason,now()))
            audit(c,'duplicate_resolved',id,{'a':a,'b':b,'action':action,'reason':reason})
        return {'canonical_id':a}

    def import_fulltext(self, id, text, origin):
        self.require('papers', id)
        if not isinstance(text,str) or not text.strip() or len(text)>4_000_000:
            raise ValueError('Provide non-empty full text, up to 4 MB.')
        with self.db.connect() as c:
            fid=uid()
            c.execute('INSERT INTO fulltexts VALUES(?,?,?,?,?,?)',(fid,id,text,digest(text),origin,now()))
            self.extract_resources(c,id,text,origin)
            audit(c,'fulltext_imported',id,{'fulltext_id':fid,'origin':origin,'sha256':digest(text)})
        return self.paper(id)

    def fetch_fulltext(self, id):
        """Try every source until one yields the article: PMC XML, known PDF links, then live lookups by identifier."""
        paper = self.paper(id)
        ids = {}
        for i in paper['identifiers']:
            if i['kind'] in ('doi', 'pmid', 'pmcid', 'arxiv'):
                ids.setdefault(i['kind'], i['value'])
        candidates = [(r['url'], r['origin']) for r in paper['resources'] if r['kind'] == 'pdf' and r['url'] and r['status'] != 'rejected']
        if not ids and not candidates:
            raise ValueError('No DOI, PMID, PMCID, arXiv ID or PDF link is available. Open the source links or import authorized text manually.')
        attempts, tried = [], set()
        callback = lambda d: self.request_event(id, d)

        def log(source, target, outcome, detail=''):
            attempts.append({'source': source, 'target': target, 'outcome': outcome, 'detail': str(detail)[:500]})

        def derived():
            # Identifier-based PDF routes that need no lookup.
            if ids.get('pmcid'):
                yield 'https://europepmc.org/articles/' + ids['pmcid'] + '?pdf=render', 'Europe PMC (PMCID)'
            if ids.get('arxiv'):
                yield 'https://arxiv.org/pdf/' + ids['arxiv'], 'arXiv (identifier)'

        def try_xml():
            epmc = self.providers.get('europepmc')
            pmcid = ids.get('pmcid')
            if not pmcid or not hasattr(epmc, 'fulltext') or ('xml', pmcid) in tried:
                return None
            tried.add(('xml', pmcid))
            try:
                text, url = epmc.fulltext(pmcid, callback)
                if not text.strip():
                    raise ValueError('Article XML contained no text.')
            except Exception as exc:
                log('europepmc', pmcid, 'failed', exc)
                return None
            log('europepmc', url, 'retrieved', 'JATS XML full text')
            self.import_fulltext(id, text, url)
            return {'source': 'europepmc', 'url': url, 'format': 'xml', 'text_extracted': True}

        def try_pdf(url, source):
            if url in tried:
                return None
            tried.add(url)
            try:
                data, final, headers = self.fetcher.get(url, limit=PDF_LIMIT, callback=callback)
            except Exception as exc:
                log(source, url, 'failed', exc)
                return None
            kind = next((v for k, v in headers.items() if k.lower() == 'content-type'), None)
            if not pdftext.is_pdf(data):
                log(source, url, 'not_pdf', f'Received {kind or "unknown content"}, not a PDF; probably a landing or sign-in page.')
                return None
            stored = self.store_pdf(id, data, Path(urlsplit(final).path).name or 'article.pdf', final, None, {'source': source, 'content_type': kind})
            with self.db.connect() as c:
                self.add_resource(c, id, 'pdf', final, 'PDF retrieved via ' + source, source + ' retrieval')
                c.execute("UPDATE resources SET status='url_reachable',access_note=?,verified=? WHERE paper_id=? AND kind='pdf' AND url=?", (f"PDF downloaded ({len(data)} bytes, sha256 {stored['pdf']['sha256']}). Access does not establish license or reuse rights.", now(), id, final))
            extracted = stored['text_extracted']
            log(source, final, 'retrieved', 'PDF stored' + ('; text extracted' if extracted else '; text could not be extracted'))
            return {'source': source, 'url': final, 'format': 'pdf', 'pdf_id': stored['pdf']['id'], 'text_extracted': extracted}

        def attempt(pending):
            for url, source in pending:
                result = try_pdf(url, source)
                if result:
                    return result

        result = try_xml() or attempt(candidates) or attempt(list(derived()))
        for locator in [] if result else self.locators:
            if not getattr(locator, 'configured', True):
                log(locator.name, '', 'skipped', getattr(locator, 'note', 'Not configured.'))
                continue
            try:
                links, found = locator.locate(dict(ids), callback)
            except Exception as exc:
                log(locator.name, '', 'failed', exc)
                continue
            log(locator.name, '', 'located', f'{len(links)} candidate links')
            for key, value in found.items():
                value = {'pmcid': pmcid_normalize, 'arxiv': arxiv_normalize}.get(key, str)(value) if value else None
                if value and not ids.get(key):
                    ids[key] = value
            with self.db.connect() as c:
                for item in links:
                    self.add_resource(c, id, item['kind'], item['url'], item['evidence'], locator.name + ' lookup')
            result = try_xml() or attempt([(l['url'], locator.name) for l in links if l['kind'] == 'pdf']) or attempt(list(derived()))
            if result:
                break
        with self.db.connect() as c:
            audit(c, 'fulltext_retrieved' if result else 'fulltext_retrieval_failed', id, {'result': result, 'attempts': attempts})
        if not result:
            summary = '; '.join(f"{a['source']}: {a['outcome']}" for a in attempts) or 'no sources available'
            raise ValueError('Full text could not be retrieved from any source (' + summary + '). Any links found were saved for manual access.')
        paper = self.paper(id)
        paper['retrieval'] = {**result, 'attempts': attempts}
        return paper

    def file(self, id):
        row = self.db.one('SELECT * FROM files WHERE id=?', (id,))
        if not row:
            raise KeyError('Record not found.')
        path = (self.files / row['path']).resolve()
        if path.parent != self.files.resolve() or not path.is_file():
            raise KeyError('Stored file is missing from the data folder.')
        return row, path.read_bytes()

    def store_pdf(self, id, data, name, origin, license=None, detail=None):
        self.require('papers', id)
        if not is_pdf(data):
            raise ValueError('The file is not a PDF.')
        if len(data) > PDF_LIMIT:
            raise ValueError('PDFs are limited to 60 MB.')
        sha = hashlib.sha256(data).hexdigest()
        ids = self.paper_ids(id)
        marks = ','.join('?' for _ in ids)
        existing = self.db.one(f'SELECT * FROM pdfs WHERE sha256=? AND paper_id IN ({marks})', [sha]+ids)
        if existing:
            return {'pdf': existing, 'reused': True, 'text_extracted': None}
        # Content-addressed files: identical bytes are stored once; rows keep per-paper provenance.
        self.pdf_dir.mkdir(parents=True, exist_ok=True)
        file = self.pdf_dir / (sha + '.pdf')
        if not file.exists():
            tmp = file.with_suffix('.tmp-' + uid())
            tmp.write_bytes(data)
            os.replace(tmp, file)
        name = re.sub(r'[\x00-\x1f/\\]+', '_', Path(str(name or '')).name).strip()[:200] or 'article.pdf'
        pid = uid()
        text, method = pdftext.extract(data)
        with self.db.connect() as c:
            c.execute('INSERT INTO pdfs VALUES(?,?,?,?,?,?,?,?)', (pid, id, name, origin, sha, len(data), license, now()))
            audit(c, 'pdf_stored', id, {'pdf_id': pid, 'origin': origin, 'sha256': sha, 'size': len(data), 'license': license, 'text_method': method if text else None, **(detail or {})})
        if text:
            # Readable text sits beside the PDF in the reader and feeds link extraction and screening evidence.
            self.import_fulltext(id, text[:4_000_000], f'PDF text ({method}) from {origin} [pdf {pid}]')
        return {'pdf': self.require('pdfs', pid), 'reused': False, 'text_extracted': bool(text)}

    def pdf_file(self, id):
        row = self.require('pdfs', id)
        file = self.pdf_dir / (row['sha256'] + '.pdf')
        if not re.fullmatch(r'[0-9a-f]{64}', row['sha256']) or not file.is_file():
            raise KeyError('The PDF file is missing from the data folder.')
        return row, file.read_bytes()

    def pdf_routes(self, paper):
        """Open-access routes in order of reliability: PMC dataset, then provider-listed PDF links."""
        found = [('pmc', i['value']) for i in paper['identifiers'] if i['kind'] == 'pmcid' and re.fullmatch(r'PMC\d+', i['value'])]
        for source in paper['sources']:
            links = json.loads(source['raw']).get('fullTextUrlList', {}).get('fullTextUrl', [])
            for link in links if isinstance(links, list) else []:
                if isinstance(link, dict) and link.get('documentStyle') == 'pdf' and isinstance(link.get('url'), str) and link['url'].startswith(('https://', 'http://')):
                    found.append(('url', link['url']))
        return list(dict.fromkeys(found))[:6]

    def fetch_pdf(self, id):
        paper = self.paper(id)
        candidates = self.pdf_routes(paper)
        if not candidates:
            raise ValueError('No PMCID or open-access PDF link is recorded for this paper. Download it through your library and upload the PDF.')
        attempts = []
        for kind, value in candidates:
            try:
                if kind == 'pmc':
                    data, url, info = self.pdf_source.pdf(value, lambda d: self.request_event(id, d))
                    return self.store_pdf(id, data, info['version'] + '.pdf', url, info.get('license'), {'source': 'PMC article dataset', **info})
                data, url = self.pdf_source.download(value, lambda d: self.request_event(id, d))
                return self.store_pdf(id, data, Path(urlsplit(url).path).name or 'article.pdf', url, None, {'source': 'Provider full-text link', 'listed_url': value})
            except Exception as exc:
                attempts.append({'source': value, 'error': str(exc)})
        with self.db.connect() as c:
            audit(c, 'pdf_retrieval_failed', id, {'attempts': attempts})
        raise ValueError('No open-access PDF could be retrieved (' + '; '.join(a['source'] + ': ' + a['error'] for a in attempts) + '). Download it through your library and upload the PDF.')

    def resource_action(self, id, action, note=''):
        r=self.require('resources',id)
        if action not in ('verify','confirm','reject'):
            raise ValueError('Invalid resource action.')
        status,detail='found_unverified',note
        if action=='verify':
            if not r['url']:
                raise ValueError('This is an availability statement, without a URL.')
            try:
                _, final, _=self.provider.transport.get(r['url'],limit=8_000_000)
                status='url_reachable'
                detail='HTTP retrieval succeeded at '+final+'. This does not establish downloadable data, its license, or its relationship to this paper.'
            except Exception as exc:
                status='access_failed'
                detail=str(exc)
        elif action=='confirm':
            if not note.strip():
                raise ValueError('Record what you inspected and verified.')
            status='researcher_verified'
        else:
            if not note.strip():
                raise ValueError('Explain why this link was rejected.')
            status='rejected'
        with self.db.connect() as c:
            c.execute('UPDATE resources SET status=?,access_note=?,verified=? WHERE id=?',(status,detail,now(),id))
            audit(c,'resource_'+action,id,{'before':r,'status':status,'note':detail})
        return self.require('resources',id)

    # ---- EyeLink data finder: PDF -> repository links -> repository file listings ----

    def scan_eyelink(self, id, pdf_url=None, background=True):
        paper = self.require('papers', id)
        id = paper['merged_into'] or id
        if pdf_url is not None and not isinstance(pdf_url, str):
            raise ValueError('PDF URL must be text.')
        pdf_url = (pdf_url or '').strip() or None
        if pdf_url and urlsplit(pdf_url).scheme not in ('http', 'https'):
            raise ValueError('PDF URL must start with http:// or https://.')
        with self.scan_lock:
            if self.db.one("SELECT id FROM eyelink_scans WHERE paper_id=? AND status IN ('queued','running')", (id,)):
                raise Conflict('An EyeLink scan for this paper is already queued or running.')
            sid = uid()
            with self.db.connect() as c:
                c.execute('INSERT INTO eyelink_scans(id,paper_id,status,created) VALUES(?,?,?,?)', (sid, id, 'queued', now()))
                audit(c, 'eyelink_scan_queued', sid, {'paper_id': id, 'pdf_url': pdf_url})
        if background:
            self.submit(sid, lambda scan_id: self.run_eyelink_scan(scan_id, pdf_url))
        else:
            self.run_eyelink_scan(sid, pdf_url)
        return self.eyelink_scan(sid)

    def scan_eyelink_batch(self, scope='unscanned', limit=200):
        if scope not in SCAN_SCOPES or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError('Choose scope unscanned, all, or included, and a limit from 1 to 1,000.')
        where = {'unscanned': "NOT EXISTS(SELECT 1 FROM eyelink_scans s WHERE s.paper_id=p.id AND s.status IN ('queued','running','completed'))",
                 'all': "NOT EXISTS(SELECT 1 FROM eyelink_scans s WHERE s.paper_id=p.id AND s.status IN ('queued','running'))",
                 'included': "(SELECT d.decision FROM decisions d WHERE d.paper_id=p.id ORDER BY d.rowid DESC LIMIT 1)='include' AND NOT EXISTS(SELECT 1 FROM eyelink_scans s WHERE s.paper_id=p.id AND s.status IN ('queued','running'))"}[scope]
        ids = [r['id'] for r in self.db.rows(f'SELECT p.id FROM papers p WHERE p.merged_into IS NULL AND {where} ORDER BY p.created LIMIT ?', (limit,))]
        queued = 0
        for pid in ids:
            try:
                self.scan_eyelink(pid)
                queued += 1
            except Conflict:
                pass
        return {'queued': queued, 'scope': scope}

    def eyelink_scan(self, id):
        scan = self.require('eyelink_scans', id)
        scan['checks'] = self.db.rows('SELECT * FROM repository_checks WHERE scan_id=? ORDER BY rowid', (id,))
        for check in scan['checks']:
            check['files'] = self.db.rows('SELECT * FROM repository_files WHERE check_id=? ORDER BY rowid', (check['id'],))
        return scan

    def eyelink_scans(self):
        return self.db.rows('SELECT s.*,p.title,p.year,p.doi FROM eyelink_scans s JOIN papers p ON p.id=s.paper_id ORDER BY s.rowid DESC LIMIT 500')

    def run_eyelink_scan(self, sid, pdf_url=None):
        scan = self.require('eyelink_scans', sid)
        pid, steps = scan['paper_id'], []

        def step(name, status, detail=''):
            steps.append({'step': name, 'status': status, 'detail': str(detail)[:2000], 'at': now()})
            with self.db.connect() as c:
                c.execute('UPDATE eyelink_scans SET steps=? WHERE id=?', (dump(steps), sid))

        try:
            with self.db.connect() as c:
                c.execute("UPDATE eyelink_scans SET status='running' WHERE id=?", (sid,))
            paper = self.paper(pid)
            pdf = self.download_pdf(paper, pdf_url, step)
            if pdf:
                with self.db.connect() as c:
                    c.execute('UPDATE eyelink_scans SET pdf_url=?,pdf_path=?,pdf_sha256=? WHERE id=?', (pdf['url'], pdf['path'], pdf['sha256'], sid))
            pmcid = next((i['value'] for i in paper['identifiers'] if i['kind'] == 'pmcid'), None)
            if pmcid and not any('fullTextXML' in f['origin'] for f in paper['fulltexts']):
                try:
                    self.fetch_fulltext(pid)
                    step('pmc_fulltext', 'retrieved', pmcid)
                except ValueError as exc:
                    step('pmc_fulltext', 'failed', exc)
            paper = self.paper(pid)
            corpus = '\n'.join([plain(paper['abstract'])] + [f['content'] for f in paper['fulltexts']] +
                               [r['url'] + ' ' + r['evidence'] for r in paper['resources'] if r['url']])
            links = eyelink.find_repository_links(corpus)
            # Links described as data come first; reference-list software links are checked last, if at all.
            links.sort(key=lambda link: not DATA_CONTEXT.search(link.evidence))
            if not links:
                step('links', 'none', 'No supported data-repository links in the PDF, full text, abstract, or stored resources.')
            elif len(links) > MAX_REPOSITORIES:
                step('links', 'capped', f'{len(links)} repository links found; checking the first {MAX_REPOSITORIES}.')
            budget, token = eyelink.Budget(), os.environ.get('ORCHARD_GITHUB_TOKEN') or os.environ.get('GITHUB_TOKEN')
            checks = []
            for link in links[:MAX_REPOSITORIES]:
                result = eyelink.check_repository(self.web, link, budget, token)
                checks.append(result)
                found = sum(eyelink.is_eyelink(f) for f in result['files'])
                self.store_check(sid, pid, link, result, found)
                step('repository', result['status'], f"{link.repository} {link.url}: {result['files_listed']} files listed, {found} .edf/.asc candidates")
            verdict = eyelink.summarize(checks)
            total = sum(eyelink.is_eyelink(f) for c in checks for f in c['files'])
            with self.db.connect() as c:
                c.execute("UPDATE eyelink_scans SET status='completed',result=?,repositories=?,eyelink_files=?,finished=? WHERE id=?", (verdict, len(checks), total, now(), sid))
                audit(c, 'eyelink_scan_completed', sid, {'paper_id': pid, 'result': verdict, 'repositories': len(checks), 'eyelink_files': total})
        except Exception as exc:
            with self.db.connect() as c:
                c.execute("UPDATE eyelink_scans SET status='failed',error=?,finished=? WHERE id=?", (f'{type(exc).__name__}: {exc}', now(), sid))
                audit(c, 'eyelink_scan_failed', sid, {'paper_id': pid, 'error': str(exc)})

    def store_check(self, sid, pid, link, result, found):
        with self.db.connect() as c:
            cid = uid()
            c.execute('INSERT INTO repository_checks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', (cid, sid, pid, link.repository, link.identifier, link.url, link.evidence[:2000], result['status'], result['files_listed'], found, dump(result['notes']), now()))
            for f in result['files']:
                c.execute('INSERT INTO repository_files VALUES(?,?,?,?,?,?,?,?,?)', (uid(), cid, f['path'], f['size'], f['url'], f['kind'], f['header'], f.get('note'), now()))
            self.add_resource(c, pid, 'code' if link.repository in ('github', 'gitlab') else 'dataset', link.url, link.evidence, 'EyeLink scan; repository recognized')

    def pdf_candidates(self, paper, pdf_url, step):
        urls = [pdf_url] if pdf_url else []
        email = os.environ.get('ORCHARD_UNPAYWALL_EMAIL') or os.environ.get('ORCHARD_CONTACT_EMAIL')
        if paper['doi'] and email:
            try:
                urls += eyelink.unpaywall_pdfs(self.web, paper['doi'], email)
            except Exception as exc:
                step('unpaywall', 'failed', f'{type(exc).__name__}: {exc}')
        for source in paper['sources']:
            links = json.loads(source['raw']).get('fullTextUrlList', {}).get('fullTextUrl', [])
            pdfs = [l for l in links if isinstance(l, dict) and l.get('documentStyle') == 'pdf' and isinstance(l.get('url'), str)] if isinstance(links, list) else []
            urls += [l['url'] for l in sorted(pdfs, key=lambda l: l.get('availabilityCode') not in ('OA', 'F'))]
        pmcid = next((i['value'] for i in paper['identifiers'] if i['kind'] == 'pmcid'), None)
        if pmcid and re.fullmatch(r'PMC\d+', pmcid):
            urls.append(f'https://europepmc.org/articles/{pmcid}?pdf=render')
        return list(dict.fromkeys(u for u in urls if urlsplit(u).scheme in ('http', 'https')))

    def download_pdf(self, paper, pdf_url, step):
        stored = next((f for f in paper['fulltexts'] if f['origin'].startswith('PDF: ')), None)
        if stored and not pdf_url:
            step('pdf', 'reused', 'PDF text already stored from ' + stored['origin'][5:])
            return None
        candidates = self.pdf_candidates(paper, pdf_url, step)
        if not candidates:
            step('pdf', 'unavailable', 'No PDF link is known for this paper. Supply a PDF URL to scan it.')
        for url in candidates[:6]:
            try:
                data, final, _ = self.web.get(url, limit=eyelink.PDF_LIMIT, headers={'Accept': 'application/pdf,*/*;q=0.5'})
                text, uris, engine = eyelink.pdf_text(data)
            except Exception as exc:
                step('pdf', 'failed', f'{url}: {type(exc).__name__}: {exc}')
                continue
            sha = hashlib.sha256(data).hexdigest()
            folder = self.db.path.parent / 'pdfs'
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{paper['id']}-{sha[:12]}.pdf"
            path.write_bytes(data)
            content = text + ('\n\nLinks embedded in the PDF:\n' + '\n'.join(uris) if uris else '')
            if content.strip():
                self.import_fulltext(paper['id'], content[:4_000_000], 'PDF: ' + final)
            step('pdf', 'downloaded', f'{final} ({len(data):,} bytes; {engine} text extraction; {len(uris)} embedded links' + ('' if text.strip() else '; no extractable text') + ')')
            return {'url': final, 'path': str(path), 'sha256': sha}
        return None

    def listing(self, q='', page=1, status='', year='', source='', resource_kind=''):
        where=['p.merged_into IS NULL']; args=[]
        if q:
            where.append('(p.title LIKE ? OR p.abstract LIKE ? OR p.authors LIKE ? OR p.doi LIKE ?)'); args += ['%'+q+'%']*4
        if year:
            where.append('p.year=?'); args.append(year)
        if source:
            where.append('EXISTS(SELECT 1 FROM source_records s WHERE s.paper_id=p.id AND s.provider=?)'); args.append(source)
        if resource_kind:
            where.append('EXISTS(SELECT 1 FROM resources r WHERE r.paper_id=p.id AND r.kind=?)'); args.append(resource_kind)
        # Include prior merged record screening history in canonical view.
        status_sql="COALESCE((SELECT d.decision FROM decisions d WHERE d.paper_id=p.id OR d.paper_id IN (WITH RECURSIVE f(id) AS (SELECT p.id UNION ALL SELECT x.id FROM papers x JOIN f ON x.merged_into=f.id) SELECT id FROM f) ORDER BY d.rowid DESC LIMIT 1),'not_screened')"
        if status:
            where.append(status_sql+'=?'); args.append(status)
        condition=' AND '.join(where)
        count=self.db.one('SELECT COUNT(*) n FROM papers p WHERE '+condition,args)['n']
        page=max(1,int(page))
        rows=self.db.rows('SELECT p.*,'+status_sql+' AS screening_status,'+status_sql.replace('d.decision','d.stage')+' AS screening_stage FROM papers p WHERE '+condition+' ORDER BY p.created DESC LIMIT 25 OFFSET ?',args+[(page-1)*25])
        return {'items':rows,'total':count,'page':page,'pages':max(1,(count+24)//25)}

    def overview(self):
        counts={}
        with self.db.connect() as c:
            for name,sql in {
                'papers':'SELECT COUNT(*) FROM papers WHERE merged_into IS NULL',
                'source_records':'SELECT COUNT(*) FROM source_records',
                'searches':"SELECT COUNT(*) FROM runs WHERE provider<>'manual-import'",
                'incomplete_searches':"SELECT COUNT(*) FROM runs WHERE status IN ('partial','failed','interrupted')",
                'pending_duplicates':"SELECT COUNT(*) FROM duplicates WHERE status='pending'",
                'data_links':"SELECT COUNT(*) FROM resources WHERE kind IN ('dataset','code','supplement') AND status<>'rejected'",
                'merged_records':'SELECT COUNT(*) FROM papers WHERE merged_into IS NOT NULL',
                'pdfs':'SELECT COUNT(DISTINCT paper_id) FROM files',
                'screening_events':'SELECT COUNT(*) FROM decisions',
                'eyelink_papers':"SELECT COUNT(DISTINCT paper_id) FROM eyelink_scans WHERE result IN ('eyelink_confirmed','eyelink_candidates')"
            }.items(): counts[name]=c.execute(sql).fetchone()[0]
        return {'project':self.db.one('SELECT * FROM project'), 'counts':counts,
                'criteria':self.db.one('SELECT * FROM criteria ORDER BY rowid DESC LIMIT 1'),
                'runs':self.db.rows('SELECT * FROM runs ORDER BY rowid DESC LIMIT 8'),
                'providers':self.provider_status()}

    def provider_status(self):
        rows, seen = [], set()
        for p in list(self.providers.values()) + self.locators:
            if p.name in seen:
                continue
            seen.add(p.name)
            rows.append({'name': p.name, 'label': getattr(p, 'label', p.name), 'search': p.name in self.providers,
                         'locate': p in self.locators, 'configured': getattr(p, 'configured', True), 'note': getattr(p, 'note', '')})
        return rows

    def repository_sweep(self, query, repositories=None, terms=None, max_pages=2, adapter=None):
        if not isinstance(query, str) or not query.strip() or len(query)>160:
            raise ValueError('Provide a short repository metadata search query.')
        repositories = repositories if repositories is not None else ['osf','dryad','zenodo','github']
        if not isinstance(repositories, list) or not repositories or len(set(repositories)) != len(repositories) or any(r not in ('osf','dryad','zenodo','github') for r in repositories):
            raise ValueError('Choose distinct supported repositories.')
        terms = terms if terms is not None else list(DEFAULT_TERMS)
        if not isinstance(terms, list) or not terms or len(terms)>60 or any(not isinstance(t,str) or not t.strip() or len(t)>80 for t in terms):
            raise ValueError('Provide 1–60 non-empty screening phrases, at most 80 characters each.')
        max_pages=int(max_pages)
        if not 1<=max_pages<=10:
            raise ValueError('Choose between 1 and 10 pages per repository.')
        sweep_id=uid(); errors=[]; adapter=adapter or RepositorySweep(getattr(self.provider,'transport',None))
        with self.db.connect() as c:
            c.execute('INSERT INTO sweep_runs VALUES(?,?,?,?,?,?,?)',(sweep_id,query.strip(),dump(terms),now(),None,'running','[]'))
            audit(c,'repository_sweep_started',sweep_id,{'query':query,'repositories':repositories,'max_pages':max_pages,'terms':terms})
        for repo in repositories:
            try:
                for project in adapter.search(repo,query,max_pages):
                    if not project['files']:
                        continue
                    pid=uid(); matches=classify((project.get('title') or '')+'\n'+(project.get('description') or ''),terms)
                    with self.db.connect() as c:
                        c.execute('INSERT OR IGNORE INTO sweep_projects(id,repository,external_id,url,title,description,doi,paper_id) VALUES(?,?,?,?,?,?,?,?)',(pid,repo,project['id'],project['url'],project.get('title'),project.get('description'),project.get('doi'),None))
                        pid=c.execute('SELECT id FROM sweep_projects WHERE repository=? AND external_id=?',(repo,project['id'])).fetchone()['id']
                        for file in project['files']:
                            c.execute('INSERT OR IGNORE INTO sweep_files(id,project_id,path,url,size,extension) VALUES(?,?,?,?,?,?)',(uid(),pid,file['path'],file.get('url'),file.get('size'),file['extension']))
                        c.execute('INSERT OR REPLACE INTO sweep_findings VALUES(?,?,?,?,?,?)',(sweep_id,pid,matches['status'],matches['reason'],dump(matches['evidence']),matches['text_source']))
                        audit(c,'repository_project_found',pid,{'sweep_id':sweep_id,'repository':repo,'files':len(project['files']),'status':matches['status']})
            except Exception as exc:
                errors.append({'repository':repo,'error':str(exc)[:500]})
        with self.db.connect() as c:
            c.execute('UPDATE sweep_runs SET finished=?,status=?,errors=? WHERE id=?',(now(),'partial' if errors else 'completed',dump(errors),sweep_id))
            audit(c,'repository_sweep_finished',sweep_id,{'errors':errors})
        return self.repository_results(sweep_id)

    def repository_results(self, sweep_id):
        sweep=self.db.one('SELECT * FROM sweep_runs WHERE id=?',(sweep_id,))
        if not sweep: raise KeyError('Sweep not found.')
        projects=self.db.rows('SELECT p.*,f.status,f.reason,f.evidence,f.text_source FROM sweep_findings f JOIN sweep_projects p ON p.id=f.project_id WHERE f.sweep_id=? ORDER BY p.repository,p.title',(sweep_id,))
        for p in projects:
            p['files']=self.db.rows('SELECT path,url,size,extension FROM sweep_files WHERE project_id=? ORDER BY path',(p['id'],))
            p['evidence']=json.loads(p['evidence'])
            p['article_review']=self.db.one('SELECT * FROM sweep_article_reviews WHERE project_id=? ORDER BY created DESC LIMIT 1',(p['id'],))
        return {'sweep':sweep,'counts':{'projects_with_files':len(projects),'candidate':sum(p['status']=='candidate' for p in projects),'needs_review':sum(p['status']=='review' for p in projects)},'projects':projects,
                'coverage_note':'Bounded metadata queries and public file listings only; this is not an exhaustive census or a PRISMA study flow. No project is automatically excluded.'}

    def review_repository_article(self, project_id, terms=None):
        """On demand: resolve a publication DOI, prefer a PDF, then PMC XML."""
        project=self.db.one('SELECT * FROM sweep_projects WHERE id=?',(project_id,))
        if not project: raise KeyError('Repository project not found.')
        terms=terms if terms is not None else list(DEFAULT_TERMS)
        if not isinstance(terms,list) or not terms or len(terms)>60 or any(not isinstance(t,str) or not t.strip() or len(t)>80 for t in terms):
            raise ValueError('Provide 1–60 screening phrases.')
        doi=doi_normalize(project['doi']); article_url=None; pdf_path=None; source='unavailable'; text=''; notes=[]
        if doi:
            try:
                page=self.provider.page('DOI:"'+doi.replace('"','')+'"',size=10)
                record=next((r for r in page.records if doi_normalize(r.get('doi'))==doi),None)
                if record:
                    article_url='https://doi.org/'+doi
                    links=record.get('fullTextUrlList',{}).get('fullTextUrl',[])
                    if shutil.which('pdftotext'):
                        for link in links if isinstance(links,list) else []:
                            url=link.get('url','') if isinstance(link,dict) else ''
                            if not url.startswith('https://') or not (url.lower().split('?')[0].endswith('.pdf') or link.get('documentStyle')=='pdf'):
                                continue
                            try:
                                data,_,_=self.provider.transport.get(url,limit=30_000_000)
                                if not data.startswith(b'%PDF-'): continue
                                folder=self.db.path.parent/'pdfs'; folder.mkdir(exist_ok=True)
                                target=folder/(uid()+'.pdf'); target.write_bytes(data)
                                result=subprocess.run(['pdftotext','-layout',str(target),'-'],capture_output=True,timeout=45,check=True)
                                text=result.stdout.decode('utf-8',errors='replace')[:4_000_000]
                                pdf_path=str(target.relative_to(self.db.path.parent)); source='pdf:'+url
                                break
                            except (ValueError,OSError,subprocess.SubprocessError) as exc:
                                notes.append('PDF retrieval or extraction failed: '+str(exc)[:180])
                    if not text and record.get('pmcid'):
                        text,source=self.provider.fulltext(record['pmcid'])
                    if not text:
                        text=plain(record.get('abstractText'))
                        if text: source='europepmc_abstract'
                else: notes.append('No Europe PMC record with the exact publication DOI.')
            except Exception as exc:
                notes.append('Article lookup or text retrieval failed: '+str(exc)[:180])
        else: notes.append('Repository metadata has no linked publication DOI.')
        result=classify(text,terms,source)
        if not text:
            result.update(status='insufficient_text',reason='No article text retrieved; do not exclude.' )
        elif source=='europepmc_abstract':
            result.update(status='review',reason='Abstract only; full-text relevance remains unknown.')
        if notes: result['reason']+=' '+'; '.join(notes)
        with self.db.connect() as c:
            c.execute('INSERT INTO sweep_article_reviews VALUES(?,?,?,?,?,?,?,?,?,?)',(uid(),project_id,doi,article_url,pdf_path,source,result['status'],result['reason'],dump(result['evidence']),now()))
            audit(c,'repository_article_reviewed',project_id,{'doi':doi,'source':source,'status':result['status'],'reason':result['reason'],'hits':result['hits']})
        return self.db.one('SELECT * FROM sweep_article_reviews WHERE project_id=? ORDER BY created DESC LIMIT 1',(project_id,))

    def export(self):
        tables=('project','documents','concepts','terms','queries','criteria','runs','papers','identifiers','source_records','discoveries','duplicates','relationships','decisions','resources','fulltexts','pdfs','files','assessments','eyelink_scans','repository_checks','repository_files','extractions','sweep_runs','sweep_projects','sweep_files','sweep_findings','sweep_article_reviews','audit')
        tables+=tuple(t for t in discovery.EXPORT_TABLES if t not in tables)
        repository=discovery.funnel(self)
        with self.db.connect() as c:
            eid=uid(); audit(c,'export_created',eid,{'tables':tables})
            # One read transaction for a consistent snapshot, including this export event.
            data={t:[dict(r) for r in c.execute('SELECT * FROM '+t)] for t in tables}
        data['manifest']={'schema_version':SCHEMA_VERSION,'application_version':__version__,'exported_at':now(),
                          'counts':{'papers': sum(p['merged_into'] is None for p in data['papers']), 'source_records':len(data['source_records']), 'discovery_events':len(data['discoveries']), 'screening_events':len(data['decisions'])},
                          'study_count':None,'prisma_note':'Paper-library records and reports are tracked, but studies are not mapped for them. Repository-first counts, including mapped studies and unknowns, are in repository_funnel.',
                          'repository_funnel':repository,
                          'pdf_note':'PDF provenance and SHA-256 hashes are exported. PDF files stay in the local data/pdfs folder and are not included.'}
        return data

    def export_zip(self):
        import zipfile
        data=self.export(); buffer=io.BytesIO()
        with zipfile.ZipFile(buffer,'w',zipfile.ZIP_DEFLATED) as z:
            z.writestr('orchard-export.json',json.dumps(data,ensure_ascii=False,indent=2))
            for table,rows in data.items():
                if table=='manifest': continue
                output=io.StringIO(newline='')
                columns=list(rows[0]) if rows else [r['name'] for r in self.db.rows('PRAGMA table_info('+table+')')]
                writer=csv.DictWriter(output,fieldnames=columns); writer.writeheader()
                if rows:
                    for row in rows:
                        # Neutralize spreadsheet formulas. JSON remains lossless.
                        safe={k: ("'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@','\t','\r')) else v) for k,v in row.items()}
                        writer.writerow(safe)
                z.writestr(table+'.csv',output.getvalue())
            report=['ORCHARD SEARCH STRATEGY REPORT', 'Exported: '+data['manifest']['exported_at'],
                    'Unknown counts remain unknown. Study-level eligibility has not been inferred.', '']
            for run in data['runs']:
                report += [f"Run {run['id']} | {run['provider']} | {run['status']}",run['query'],
                           f"Parameters: {run['parameters']}",f"Started: {run['created']} | Finished: {run['finished']}",
                           f"Stored: {run['retrieved']} | Provider hit count: {run['total']} | Error: {run['error']}",'']
            z.writestr('search-strategy.txt','\n'.join(report))
            z.writestr('repository-prisma.txt',discovery.prisma_text(data['manifest']['repository_funnel']))
            z.writestr('repository-prisma.json',json.dumps(data['manifest']['repository_funnel'],ensure_ascii=False,indent=2))
        return buffer.getvalue()
