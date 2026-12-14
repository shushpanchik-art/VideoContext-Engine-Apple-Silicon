import hashlib,json,sys,types,io,zipfile,numpy as np,sklearn
from pathlib import Path
from fractions import Fraction
sha=lambda b:hashlib.sha256(b).hexdigest()
D=Path('ocr-prod-child-exact12')
pins={'VCE-OCR-S-heldout12-20261214.zip':'a65447a69af9bf1ed7fbf1d7f6f79301bcd118547aa8676663818f72d89e826f','VCE-new-frame-selector-pilot-20261214.zip':'8d1cdb15e461bc466e3a1bd1fd5f29e1681504c744b541842a07c2473b92adfc','SELECTOR-FEATURES.zip':'56c9413acc30686e79316e661906e235032593cb240aa391569ae8280e2e6872','mac-vision-full12.zip':'e2fabefca49ce63ac45a150a661e551f8b62576861ca10e3b7e5bf37beade3ca'}
zs={}
for name,pin in pins.items():
 b=(D/name).read_bytes(); assert sha(b)==pin; z=zipfile.ZipFile(io.BytesIO(b));assert z.testzip() is None;zs[name]=z
r,p,o,v=zs.values()
official=json.loads(r.read('selector-ocr-ab-12/REPORT.json'));assert sha(r.read('run_ocr_selector_ab.py'))==official['script_sha256'] and official['source_sha256']==pins['SELECTOR-FEATURES.zip']
def module(name,patch=lambda s:s):
 m=types.ModuleType(name); m.__file__=str(D/(name+'.py'));sys.modules[name]=m;exec(compile(patch(p.read(name+'.py').decode()),m.__file__,'exec'),m.__dict__);return m
selector=module('selector')
corpus=module('corpus',lambda s:s.replace("json.loads((Path(__file__).parent/'declared.json').read_text())",repr(json.loads(p.read('declared.json')))))
train=module('train')
m=[];V=[];O=[];S=[];joins=[]
oo={}
for n in o.namelist():
 for a in json.loads(o.read(n))['rows']:
  k=(a['video'],a['ordinal']);assert k not in oo;oo[k]=a
for n,rs in official['vision_sets']:
 b=v.read('features-vision/'+n);assert sha(b)==rs
 with np.load(io.BytesIO(b),allow_pickle=False) as z:
  x=z['x'];m0=[json.loads(j) for j in z['meta']]
 n=int(n[:2]);assert x.shape==(corpus.COUNT[str(n)][0],1110) and len(m0)==len(x)
 old=None; pts=None; labs=[]
 for i,a in enumerate(m0,1):
  b=oo.pop((n,i)); assert a['video']==n and a['ordinal']==i and (a['pixels'],a['target'],a['pts'])==(b['pixels'],b['target'],b['pts'])
  assert pts is None or Fraction(a['pts'])>pts
  assert len(b['ordinary'])==7 and len(b['structured'])==13 and a['target'] in (-1,0,1)
  pts=Fraction(a['pts']); a['previous_pixels']=old; old=a['pixels'];O.append(b['ordinary']);S.append(b['structured']);labs.append(a['target'])
 assert labs.count(1)==corpus.COUNT[str(n)][1] and len({a['family'] for a in m0})==1
 m.extend(m0);V.extend(x);joins.append(dict(row=n,family=m0[0]['family'],frames=len(x),positives=labs.count(1),negative=labs.count(0),disputed=labs.count(-1),exact_vision_npz_sha256=rs))
assert len(m)==2667 and not oo
V,O,S=map(np.asarray,(V,O,S))
assert all(np.isfinite(a).all() for a in (V,O,S)) and np.max(np.abs(np.linalg.norm(V[:,342:],axis=1)-1))<1e-5
A=np.hstack((V,O));X=np.hstack((A,S));assert X.shape==(2667,1130)
y=np.array([a['target'] for a in m]); assert sum(y==1)==210
allix=list(range(len(m)));fam=sorted({a['family'] for a in m})
prior={}
for j in r.read('selector-ocr-ab-12/DECISIONS.jsonl').splitlines():
 a=json.loads(j);k=(a['arm'],a['video'],a['ordinal'],a['pixels']);assert k not in prior;prior[k]=a
pstats=[]
for k,xx in [('vision+ordinary',A),('vision+ordinary+structured',X)]:
 diff=0.; bad=0; sent=tp=fp=uncertain=0
 for f in fam:
  te=[i for i in allix if m[i]['family']==f]
  tr=train.split(allix,te,m);th=train.calibrate(xx,y,m,tr)
  assert all(th==j['threshold'] for j in official['rows'] if (j['arm'],j['family'])==(k,f))
  a=selector.probabilities(xx[te],train.model_fit(xx,y,m,tr));p0=train.routed(a,te,m,th)
  for i,sc,sp in zip(te,a,p0,strict=True):
   row=m[i];p1=prior.pop((k,row['video'],row['ordinal'],row['pixels']))
   diff=max(diff,abs(float(sc)-p1['score']));bad+=bool(sp)!=p1['dispatch']
  st=train.binary_stats(y[te],p0); sent+=int(sum(p0));tp+=st['tp'];fp+=st['fp'];uncertain+=st['uncertain_sent']
 pstats.append(dict(arm=k,decisions=2667,differing_dispatch=bad,max_score_delta=diff,sent=sent,tp=tp,fp=fp,uncertain=uncertain))
 print('FOLD_PARITY',pstats[-1],file=sys.stderr,flush=True)
 assert bad==0 and diff<1e-8
assert not prior and [(q['sent'],q['tp']) for q in pstats]==[(247,51),(311,68)]
th=train.calibrate(X,y,m,allix)
fit=train.model_fit(X,y,m,allix);assert fit==train.model_fit(X,y,m,allix)
fit.update(default_threshold=th,backend='apple-vision-r2+ordinary+structured',state='frozen_full_locked_corpus_not_independently_benchmarked')
schema={'selector_schema':'visual-corpus-first-v1','feature_count':1130,'ordered_blocks':[{'start':0,'stop':342,'name':'raw-visual-handcrafted-plus-prior-frame-luminance','exact_extractor':'selector.py'},{'start':342,'stop':1110,'name':'L2-normalized VNGenerateImageFeaturePrintRequestRevision2', 'usesCPUOnly':True,'orientation':'up','exact_extractor':'mac_corpus.py and vision.swift'},{'start':1110,'stop':1117,'name':'Apple OCR ordinary aggregate'},{'start':1117,'stop':1130,'name':'Apple OCR structured document aggregate'}]}
fit['feature_schema']=schema
codec=lambda j:(json.dumps(j,sort_keys=True,separators=(',',':'),allow_nan=False)+'\n').encode()
first=np.array(fit['mean']); scale=np.array(fit['scale']); w=np.array(fit['weights'])
j=int(np.argmax(np.abs(w)))
fixtures=[first.copy() for _ in range(4)]
probs=[max(.001,th-.004),min(.999,th+.002),min(.999,th+.006),min(.999,th+.006)]
assert probs[0]<th<probs[1]<probs[2]
for a,s in zip(fixtures,probs):a[j]+=scale[j]*(np.log(s/(1-s))-fit['intercept'])/w[j]
fr=[dict(ordinal=k+1,pts=str(k+1),pixels=hashlib.sha256(str(1 if k in (1,2) else k).encode()).hexdigest()) for k in range(4)]
score=selector.probabilities(fixtures,fit)
fr=[dict(f,features=a.tolist(),expected_score=float(s),expected_dispatch=bool(d['send_to_vlm'])) for f,a,s,d in zip(fr,fixtures,score,selector.decisions(score,fr,th),strict=True)]
assert [a['expected_dispatch'] for a in fr]==[False,False,True,True]
receipt=dict(kind='deterministic_full_corpus_refit_not_new_holdout',threshold=th,training_video_count=12,training_frames=len(m),training_pos=int(sum(y==1)),training_neg=int(sum(y==0)),not_fit_disputed=int(sum(y==-1)),family=fam,joins=joins,input_archives=pins,method_file_hashes={n:sha(p.read(n)) for n in ('train.py','selector.py','mac_corpus.py','vision.swift')},official_runner_sha256=official['script_sha256'],x_f64_le_sha256=sha(X.astype('<f8',copy=False).tobytes(order='C')),target_i8_sha256=sha(y.astype('i1').tobytes()),model_sha256=sha(codec(fit)),numpy=np.__version__,scikit_learn=sklearn.__version__,official_replay=pstats,validation_fixture_sha256=sha(codec(fr)))
print('MODEL '+codec(fit).decode().rstrip())
print('RECEIPT '+codec(receipt).decode().rstrip())
print('FIXTURES '+codec(fr).decode().rstrip())
