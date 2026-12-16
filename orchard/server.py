"""HTTP interface; no dependency installation required.

By default Orchard is local-only. For a hosted deployment it still binds to
127.0.0.1 and sits behind an authenticating reverse proxy: --public-url adds
the site's host/origin to the allow-list and --user-header names the header
in which the proxy passes the signed-in username (recorded on every audit event).
"""
import argparse
import json
import os
import re
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from .db import ACTOR
from .service import Service, Conflict
from . import credentials, discovery, extraction
from .buildinfo import build_info
from .providers import PDF_LIMIT

STATIC=Path(__file__).parent/'static'
CSP="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
# Browser PDF viewers run as plugins in the response's own document, so a stricter policy would blank them.
PDF_CSP="frame-ancestors 'self'"
USERNAME=re.compile(r'[^\x00-\x1f\x7f]{1,200}')


class Handler(BaseHTTPRequestHandler):
    server_version='Orchard/0.2'

    def send(self, status, body, kind='application/json; charset=utf-8', download=None, inline=None, cache='no-store', csp=CSP):
        if not isinstance(body,bytes): body=json.dumps(body,ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type',kind)
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control',cache)
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',csp)
        if download: self.send_header('Content-Disposition','attachment; filename="'+download+'"')
        if inline: self.send_header('Content-Disposition','inline; filename="'+inline+'"')
        self.end_headers()
        self.wfile.write(body)

    def valid_host(self):
        expected={f'127.0.0.1:{self.server.server_port}',f'localhost:{self.server.server_port}'}
        host=self.headers.get('Host','')
        if host not in expected|self.server.public_hosts:
            self.send(403,{'error':'Orchard accepts local-host requests only.'}); return False
        origin=self.headers.get('Origin')
        if origin and origin not in {'http://'+h for h in expected}|self.server.public_origins:
            self.send(403,{'error':'Cross-origin requests are not allowed.'}); return False
        return True

    def identify(self):
        """Read the username set by the authenticating proxy; refuse requests without one."""
        header=self.server.user_header
        if not header: return True
        user=self.headers.get(header,'').strip()
        if not USERNAME.fullmatch(user):
            self.send(401,{'error':'Sign in required. Orchard did not receive a username from the login proxy.'}); return False
        ACTOR.set(user)
        return True

    def log_message(self, format, *args):
        # Behind the proxy every client is 127.0.0.1, so name the signed-in user instead.
        user=ACTOR.get()
        if user: return super().log_message('user=%s '+format, user, *args)
        return super().log_message(format, *args)

    def handle_one_request(self):
        # Each request starts unattributed, even on a reused keep-alive connection.
        token=ACTOR.set(None)
        try: super().handle_one_request()
        finally: ACTOR.reset(token)

    def do_GET(self):
        if not self.valid_host() or not self.identify(): return
        try:
            self.get()
        except (BrokenPipeError,ConnectionResetError): return  # the browser left (navigation or reload)
        except KeyError as e: self.send(404,{'error':str(e)})
        except ValueError as e: self.send(400,{'error':str(e)})
        except Exception as e:
            self.log_error('%s',str(e)); self.send(500,{'error':'Internal error. Inspect the local terminal log.'})

    def get(self):
        s=self.server.service
        parsed=urlparse(self.path); path=parsed.path; args={k:v[-1] for k,v in parse_qs(parsed.query).items()}
        if path=='/api/session': return self.send(200,{'user':ACTOR.get(),'authenticated':bool(self.server.user_header)})
        if path=='/api/version': return self.send(200,self.server.build)
        if path=='/api/credentials': return self.send(200,credentials.status(s))
        if path=='/api/overview': return self.send(200,s.overview())
        if path.startswith('/api/discovery'): return self.discovery_get(s,path,args)
        if path.startswith('/api/reader/'):
            # Documents saved by the earlier prototype, including its PDFs.
            doc=discovery.document(s,path.split('/')[-1])
            if '/pdf/' in path:
                if not doc['pdf_path']: raise KeyError('PDF unavailable')
                file=s.db.path.parent/'pdfs'/doc['pdf_path']
                if file.parent.resolve()!=(s.db.path.parent/'pdfs').resolve(): raise ValueError('Invalid PDF path')
                return self.send(200,file.read_bytes(),'application/pdf',csp=PDF_CSP)
            return self.send(200,doc)
        if path.startswith('/api/fulltexts/'): return self.send(200,discovery.fulltext(s,path.split('/')[-1]))
        if path=='/api/repository-sweeps': return self.send(200,s.db.rows('SELECT * FROM sweep_runs ORDER BY started DESC LIMIT 25'))
        if path.startswith('/api/repository-sweeps/'): return self.send(200,s.repository_results(path.split('/')[-1]))
        if path=='/api/documents': return self.send(200,s.db.rows('SELECT id,name,sha256,created FROM documents ORDER BY rowid DESC'))
        if path.startswith('/api/documents/'): return self.send(200,s.document(path.split('/')[-1]))
        if path=='/api/queries': return self.send(200,s.db.rows('SELECT * FROM queries ORDER BY rowid DESC'))
        if path=='/api/runs': return self.send(200,s.db.rows('SELECT * FROM runs ORDER BY rowid DESC'))
        if path=='/api/papers': return self.send(200,s.listing(**{k:v for k,v in args.items() if k in ('q','page','status','year','source','resource_kind')}))
        if path.startswith('/api/papers/'): return self.send(200,s.paper(path.split('/')[-1]))
        if path.startswith('/api/pdfs/'):
            row,data=s.pdf_file(path.split('/')[-1])
            name=re.sub(r'[^A-Za-z0-9._-]+','_',row['name'])
            # Stored PDFs are content-addressed and never change, so the browser may keep them.
            return self.send(200,data,'application/pdf',inline=name if name.lower().endswith('.pdf') else name+'.pdf',cache='private, max-age=86400, immutable',csp=PDF_CSP)
        if path=='/api/duplicates': return self.send(200,s.db.rows('SELECT d.*,a.title title_a,b.title title_b,a.year year_a,b.year year_b,a.doi doi_a,b.doi doi_b FROM duplicates d JOIN papers a ON a.id=d.a JOIN papers b ON b.id=d.b ORDER BY d.rowid DESC'))
        if path.startswith('/api/files/'):
            row,data=s.file(path.split('/')[-1])
            return self.send(200,data,'application/pdf',row['sha256'][:16]+'.pdf')
        if path=='/api/resources':
            return self.send(200,s.db.rows('SELECT r.*,p.title FROM resources r JOIN papers p ON p.id=r.paper_id ORDER BY r.rowid DESC'))
        if path.startswith('/api/extractions/'): return self.send(200,extraction.get(s,path.split('/')[-1]))
        if path=='/api/eyelink': return self.send(200,s.eyelink_scans())
        if path.startswith('/api/eyelink/'): return self.send(200,s.eyelink_scan(path.split('/')[-1]))
        if path=='/api/audit':
            page=max(1,int(args.get('page',1)))
            q=args.get('q','')
            return self.send(200,s.db.rows('SELECT * FROM audit WHERE event LIKE ? OR entity_id LIKE ? OR actor LIKE ? ORDER BY id DESC LIMIT 100 OFFSET ?',('%'+q+'%','%'+q+'%','%'+q+'%',(page-1)*100)))
        if path=='/api/export':
            if args.get('format')=='prisma':
                return self.send(200,discovery.prisma_text(discovery.funnel(s)).encode(),'text/plain; charset=utf-8','orchard-repository-prisma.txt')
            if args.get('format')=='json':
                return self.send(200,json.dumps(s.export(),ensure_ascii=False,indent=2).encode(),download='orchard-export.json')
            return self.send(200,s.export_zip(),'application/zip','orchard-export.zip')
        files={'/':'index.html','/app.js':'app.js','/discovery.js':'discovery.js','/style.css':'style.css','/discovery.css':'discovery.css'}
        if path in files:
            file=STATIC/files[path]
            kind={'.html':'text/html; charset=utf-8','.js':'text/javascript; charset=utf-8','.css':'text/css; charset=utf-8'}[file.suffix]
            return self.send(200,file.read_bytes(),kind)
        self.send(404,{'error':'Not found'})

    def do_POST(self):
        if not self.valid_host() or not self.identify(): return
        try:
            parsed=urlparse(self.path)
            if re.fullmatch(r'/api/papers/[^/]+/pdf',parsed.path):
                return self.send(200,self.upload_pdf(parsed))
            if self.headers.get('Content-Type','').split(';')[0]!='application/json':
                raise ValueError('Send application/json.')
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=12_000_000: raise ValueError('Request must be between 1 byte and 12 MB.')
            data=json.loads(self.rfile.read(size))
            if not isinstance(data,dict): raise ValueError('JSON object required.')
            result=self.post(urlparse(self.path).path,data)
            self.send(200,result or {'ok':True})
        except (BrokenPipeError,ConnectionResetError): return
        except Conflict as e: self.send(409,{'error':str(e)})
        except KeyError as e: self.send(404,{'error':str(e)})
        except (ValueError,TypeError) as e: self.send(400,{'error':str(e)})
        except Exception as e:
            self.log_error('%s',str(e)); self.send(500,{'error':'Internal error. Inspect the local terminal log.'})

    def upload_pdf(self,parsed):
        if self.headers.get('Content-Type','').split(';')[0]!='application/pdf':
            raise ValueError('Send the file as application/pdf.')
        size=int(self.headers.get('Content-Length','0'))
        if not 0<size<=PDF_LIMIT: raise ValueError('PDF must be between 1 byte and 60 MB.')
        name=parse_qs(parsed.query).get('name',['article.pdf'])[-1]
        return self.server.service.store_pdf(parsed.path.split('/')[-2],self.rfile.read(size),name,'Uploaded by researcher: '+name)

    def discovery_get(self,s,path,args):
        if path=='/api/discovery': return self.send(200,discovery.overview(s))
        if path=='/api/discovery/projects': return self.send(200,discovery.projects(s,**{k:v for k,v in args.items() if k in ('q','match','relevance','decision','page')}))
        if path.startswith('/api/discovery/project/'): return self.send(200,discovery.project_detail(s,path.split('/')[-1]))
        if path.startswith('/api/discovery/jobs/'): return self.send(200,discovery.job_detail(s,path.split('/')[-1]))
        if path.startswith('/api/discovery/documents/'): return self.send(200,discovery.document(s,path.split('/')[-1]))
        if re.fullmatch(r'/api/discovery/download-preview/[^/]+',path):
            return self.send(200,discovery.download_preview(s,path.split('/')[-1]))
        if path.startswith('/api/discovery/downloads/'): return self.send(200,discovery.batch_detail(s,path.split('/')[-1]))
        if path=='/api/discovery/config': return self.send(200,discovery.config_view(s))
        if path=='/api/discovery/funnel': return self.send(200,discovery.funnel(s))
        raise KeyError('Unknown discovery resource.')

    def discovery_post(self,s,op,b):
        pick=lambda *keys: {k:b[k] for k in keys if k in b}
        if op=='start': return discovery.start(s,b)
        if op=='cancel': return discovery.cancel(s,b['job_id'])
        if op=='resume': return discovery.resume(s,b['job_id'])
        if op=='inspect': return discovery.inspect(s,b['project_id'])
        if op=='assess': discovery.assess(s,b['project_id']); return discovery.project_detail(s,b['project_id'])
        if op=='publication': return discovery.publication_action(s,**pick('project_id','action','reviewer','reason','candidate_id','doi','url','title','authors','year','force'))
        if op=='retrieve': return discovery.retrieve(s,b['project_id'],b['paper_id'])
        if op=='decision': return discovery.decide(s,**pick('project_id','decision','reason','reviewer','exclusion_reason','evidence','version','criteria_id'))
        if op=='study': return discovery.study_action(s,**pick('project_id','action','reviewer','study_id','label','note'))
        if op=='relation': return discovery.relation_action(s,**pick('relation_id','status','reviewer','reason'))
        if op=='config': return discovery.save_config(s,b.get('text'),b.get('document_id'))
        if op=='download-plan': return discovery.download_plan(s,b['project_id'],b.get('file_ids'),b.get('target') or 'local')
        if op=='download': return discovery.download(s,b['project_id'],b.get('file_ids'),b.get('reviewer'),bool(b.get('confirm_large')),target=b.get('target') or 'local')
        if op=='download-action': return discovery.download_action(s,b['batch_id'],b['action'])
        raise KeyError('Unknown discovery operation.')

    def post(self,path,b):
        s=self.server.service
        if path.startswith('/api/discovery/'): return self.discovery_post(s,path[len('/api/discovery/'):],b)
        if path=='/api/project': return s.set_project(b.get('name',''),b.get('question',''))
        if path=='/api/documents': return s.import_document(b.get('name','Imported text'),b.get('text',''))
        if path=='/api/queries': return s.save_query(**b)
        if path=='/api/generate': return s.generate_query(**b)
        if path=='/api/search': return s.search(**b)
        if path=='/api/repository-sweeps': return s.repository_sweep(**b)
        if path=='/api/repository-article-review': return s.review_repository_article(b['project_id'],b.get('terms'))
        if path=='/api/resume': return s.resume(b['id'])
        if path=='/api/records': return s.import_records(b.get('name','Imported records'),b['records'])
        if path=='/api/criteria': return s.save_criteria(b.get('inclusion',''),b.get('exclusion',''))
        if path=='/api/screen': return s.screen(**b)
        if path=='/api/assess': return s.assess(**b)
        if path=='/api/metadata': return s.update_metadata(**b)
        if path=='/api/duplicates': return s.resolve_duplicate(**b)
        if path=='/api/fulltext': return s.import_fulltext(**b)
        if path=='/api/fetch-fulltext': return s.fetch_fulltext(b['id'])
        if path=='/api/fetch-pdf': return s.fetch_pdf(b['id'])
        if path=='/api/resource': return s.resource_action(**b)
        if path=='/api/credentials/anthropic': return credentials.save_anthropic_key(s,b.get('key',''))
        if path=='/api/credentials/anthropic/clear': return credentials.clear_anthropic_key(s)
        if path=='/api/extract': return extraction.start(s,b['id'],b.get('fulltext_id'),b.get('effort'),model=b.get('model'))
        if path=='/api/eyelink-scan': return s.scan_eyelink(b['id'],b.get('pdf_url'))
        if path=='/api/eyelink-scan-all': return s.scan_eyelink_batch(b.get('scope','unscanned'),b.get('limit',200))
        raise KeyError('Unknown API operation.')


def public_site(url):
    """Return the (Host, Origin) a browser uses for the public URL, e.g. https://orchard.example.org."""
    parsed=urlparse(url or '')
    if parsed.scheme not in ('http','https') or not parsed.netloc or parsed.path not in ('','/') or parsed.query:
        raise ValueError('--public-url must look like https://orchard.example.org (no path).')
    return parsed.netloc.lower(),f'{parsed.scheme}://{parsed.netloc.lower()}'


def make_server(service,port=8765,public_url=None,user_header=None):
    # Always loopback: remote access goes through the authenticating proxy on the same machine.
    server=ThreadingHTTPServer(('127.0.0.1',port),Handler)
    server.service=service
    server.public_hosts,server.public_origins=set(),set()
    if public_url:
        host,origin=public_site(public_url)
        server.public_hosts.add(host); server.public_origins.add(origin)
    if user_header is not None and not re.fullmatch(r'[A-Za-z0-9-]+',user_header):
        raise ValueError('--user-header must be a plain HTTP header name such as X-Remote-User.')
    server.user_header=user_header or None
    server.build=build_info()  # read once: the commit this process loaded, not whatever is checked out later
    return server


def main():
    parser=argparse.ArgumentParser(description='Orchard local literature search workspace')
    parser.add_argument('--port',type=int,default=8765)
    parser.add_argument('--data-dir',default=os.environ.get('ORCHARD_DATA_DIR',str(Path(__file__).resolve().parent.parent/'data')))
    parser.add_argument('--public-url',default=os.environ.get('ORCHARD_PUBLIC_URL') or None,help='Public site URL served by the reverse proxy, e.g. https://orchard.example.org')
    parser.add_argument('--user-header',default=os.environ.get('ORCHARD_USER_HEADER') or None,help='Header carrying the proxy-authenticated username, e.g. X-Remote-User. Requests without it are refused.')
    args=parser.parse_args()
    if args.public_url and not args.user_header:
        parser.error('--public-url requires --user-header so every action is attributed to a signed-in user.')
    data=Path(args.data_dir).resolve()
    service=Service(data/'orchard.sqlite3')
    try:
        server=make_server(service,args.port,args.public_url,args.user_header)
    except (OSError,ValueError):
        service.close(); raise
    print(f'Orchard is running at http://127.0.0.1:{server.server_port}',flush=True)
    build=server.build
    print(f"Version {build['version']} (commit {build['commit'] or 'unknown'})",flush=True)
    print(f'Database: {data / "orchard.sqlite3"}',flush=True)
    if args.public_url: print(f'Accepting proxied requests for {args.public_url}',flush=True)
    if args.user_header: print(f'Signed-in username read from the {args.user_header} header',flush=True)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        server.server_close(); service.close()


if __name__=='__main__': main()
