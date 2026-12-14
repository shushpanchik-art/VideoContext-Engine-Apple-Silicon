import math, re, unicodedata
def safe(values):
 return math.log1p(len(values))

def text_features(s):
 s=unicodedata.normalize('NFKC',s).casefold()
 chars=[c for c in s if not c.isspace()]
 ts=set(re.findall(r'\w+(?:[-./]\w+)*',s))
 return ts,[safe(chars),safe(ts),safe(s.splitlines()),sum(c.isdigit() for c in chars)/max(1,len(chars)),
  sum(0x3000<=ord(c)<=0x9fff for c in chars)/max(1,len(chars))]
def combine(row):
 d=row['document'];o=row['old']; dt='\n'.join(x['text'] for x in d); ot='\n'.join(x['text'] for x in o)
 old,oa=text_features(ot);new,na=text_features(dt)
 tables=[t for x in d for t in x['table']]; cells=[c for t in tables for rr in t for c in rr]
 return oa+[safe(o),sum(a.get('confidence',0) for a in o)/max(1,len(o))],na+[safe(tables),safe(cells),
  safe([r for x in d for r in x['lists']]),safe([r for x in d for r in x['barcodes']]),
  safe(new-old),safe(old-new),len(new&old)/max(1,len(new|old)),float(bool(new) and not bool(old))]
