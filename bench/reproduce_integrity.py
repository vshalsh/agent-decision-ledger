"""Reproduce the ADL manuscript experiment without additional packages.
Usage: python bench/reproduce_integrity.py /path/to/agent-decision-ledger > results.jsonl
Use the manuscript's evaluated revision of the repository to compare results.
Writes only to a temporary directory; the checkout and original ledger are unchanged.
"""
import hashlib, json, os, pathlib, random, subprocess, sys, tempfile
from collections import Counter
from html.parser import HTMLParser
if len(sys.argv) != 2:
    raise SystemExit("Usage: python bench/reproduce_integrity.py /path/to/agent-decision-ledger")
repo = pathlib.Path(sys.argv[1]).resolve()
if not (repo / 'examples' / 'demo_agent.py').is_file():
    raise SystemExit("ADL checkout not found")
sys.path.insert(0, str(repo))
env = dict(os.environ, PYTHONPATH=str(repo))
temp = tempfile.TemporaryDirectory()
root = pathlib.Path(temp.name) / 'demo.jsonl'
subprocess.run([sys.executable, str(repo/'examples'/'demo_agent.py'), str(root)],
               cwd=repo, env=env, stdout=sys.stderr, check=True)
from decision_ledger import verify_file
from decision_ledger.report import write_report
from decision_ledger.chain import canonical_json, compute_hash
lines = root.read_bytes().splitlines(keepends=True)
entries = [json.loads(x) for x in lines]
original = verify_file(root)
rng = random.Random(20261230)
class Parser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.entries=[]
    def handle_starttag(self, tag, attrs):
        a=dict(attrs)
        if tag=='article' and 'data-seq' in a:
            self.entries.append((int(a['data-seq']),a['data-kind'],a['data-actor'],a['data-ts']))
def check(path, data):
    path.write_bytes(data)
    r=verify_file(path)
    return {'ok':r.ok,'verified':r.entries,'first_break':r.first_break.seq if r.first_break else None,'reason':r.first_break.reason if r.first_break else None}
def cli(path):
    p=subprocess.run([sys.executable,'-m','decision_ledger','verify',str(path),'--format','json','--expect-head',original.head,'--min-entries',str(original.entries)], capture_output=True,text=True,cwd=repo,env=env)
    return {'exit_code':p.returncode,'status':json.loads(p.stdout)['status']}
def independent(data):
    prev='0'*64
    for i,line in enumerate(data.splitlines(keepends=True),1):
        try:
            e=json.loads(line)
            body={k:v for k,v in e.items() if k!='hash'}
            canon=json.dumps(body,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False)
            full=json.dumps(e,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False)+'\n'
            good=(full.encode('ascii')==line and e['seq']==i and e['prev_hash']==prev and hashlib.sha256((prev+canon).encode()).hexdigest()==e['hash'])
            if not good: return False,i
            prev=e['hash']
        except Exception: return False,i
    return True,None
with tempfile.TemporaryDirectory() as d:
    p=pathlib.Path(d)/'x.jsonl'
    hits=0; exact=0; independent_hits=0; reasons=Counter()
    # One reproducible mutation per event, plus one newline mutation per event.
    for idx,line in enumerate(lines):
        for offset in [rng.randrange(len(line)-1), len(line)-1]:
            mut=bytearray(line); mut[offset]^=rng.choice([1,2,4,8,16,32,64,128])
            mutated=b''.join(lines[:idx]+[bytes(mut)]+lines[idx+1:])
            r=check(p,mutated)
            hits+=not r['ok']; exact+=r['first_break']==idx+1
            independent_hits+=independent(mutated)==(False,idx+1);reasons[r['reason']]+=1
    print(json.dumps({'original_entries':len(entries),'head':original.head,'bytes':root.stat().st_size,'independent_original':independent(root.read_bytes()),'mutations':2*len(lines),'detected':hits,'localized':exact,'independent_localized':independent_hits,'reasons':reasons}))
    for label,data in [('delete_entry_100',b''.join(lines[:99]+lines[100:])),('swap_entries_100_101',b''.join(lines[:99]+[lines[100],lines[99]]+lines[101:])),('delete_final_64',b''.join(lines[:200])),('empty',b''),('partial_final_entry',root.read_bytes()[:-1])]:
        print(json.dumps({'case':label,'chain':check(p,data),'anchored':cli(p)}))
    # Simulate complete replacement with recomputed hashes; not a security guarantee.
    rebuilt=[];prev='0'*64
    for e in entries:
        if e['seq']==100: e['payload']['study_marker']='modified'
        e['prev_hash']=prev;e['hash']=compute_hash(prev,e);prev=e['hash'];rebuilt.append((canonical_json(e)+'\n').encode('ascii'))
    print(json.dumps({'case':'recompute_chain_after_edit','chain':check(p,b''.join(rebuilt)),'anchored':cli(p)}))
    out=pathlib.Path(d)/'report.html';write_report(root,out);parser=Parser();parser.feed(out.read_text())
    expected=[(e['seq'],e['kind'],e['actor'],e['ts']) for e in entries]
    print(json.dumps({'case':'report_fidelity','rows':len(parser.entries),'exact_rows':parser.entries==expected,'kinds':Counter(e['kind'] for e in entries)}))

temp.cleanup()
