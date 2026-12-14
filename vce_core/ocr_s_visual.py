"""Clean, empirical VLM frame triage. Fit with independent labels; image-only inference."""
from PIL import Image
import numpy as np
import hashlib
SCHEMA='visual-corpus-first-v1'
def features(image, previous=None, seconds=None):
    if seconds is not None and (not np.isfinite(seconds) or seconds<=0):raise ValueError('non-increasing timestamp')
    im=image.convert('RGB')
    p=np.asarray(im.resize((96,64),Image.Resampling.BOX),np.float32)/255.
    lum=p@np.array([.2126,.7152,.0722],np.float32)
    sat=p.max(axis=2)-p.min(axis=2)
    dy,dx=np.gradient(lum); mag=np.hypot(dx,dy)
    ang=np.mod(np.arctan2(dy,dx),np.pi)
    low=np.asarray(im.resize((24,16),Image.Resampling.BOX),np.float32)/255.
    gray=low@np.array([.2126,.7152,.0722],np.float32)
    delta=np.abs(gray-previous) if previous is not None else np.zeros_like(gray)
    out=[float(previous is not None),float(np.log1p(seconds or 0)),float(np.log(im.width/im.height))]
    # Spatial/color structure and context are features; none are a dispatch rule.
    for ys in (slice(0,64),slice(0,32),slice(32,64)):
      for xs in (slice(0,96),slice(0,48),slice(48,96)):
        color=p[ys,xs]; l=lum[ys,xs]; s=sat[ys,xs]; a=ang[ys,xs]; m=mag[ys,xs]
        out.extend(color.mean((0,1)));out.extend(color.std((0,1)))
        out.extend([l.std(),s.mean(),s.std(),m.mean(),m.std()])
        out.extend(np.histogram(a,bins=8,range=(0,np.pi),weights=m)[0]/max(m.sum(),1e-8))
        out.extend(np.histogram(l,bins=8,range=(0.,1.))[0]/l.size)
    for y in range(0,16,4):
      for x in range(0,24,4):
        d=delta[y:y+4,x:x+4];q=gray[y:y+4,x:x+4]
        out.extend([q.mean(),q.std(),d.mean(),d.max()])
    return np.asarray(out,dtype=np.float64),gray
def probabilities(x, model):
    if model['schema']!=SCHEMA:raise ValueError('feature schema')
    a=np.asarray(x,dtype=np.float64)
    if a.ndim!=2 or a.shape[1]!=len(model['mean']) or not np.isfinite(a).all():raise ValueError('invalid feature data')
    z=(a-np.asarray(model['mean']))/np.asarray(model['scale'])
    logits=z@np.asarray(model['weights'])+float(model['intercept'])
    if not np.isfinite(logits).all():raise ValueError('invalid score')
    return 1/(1+np.exp(-np.clip(logits,-80,80)))
def decisions(scores, rows, threshold, budget=None):
    if not 0<=threshold<=1 or len(scores)!=len(rows):raise ValueError('threshold or length')
    if budget is not None and (not isinstance(budget,int) or budget<0):raise ValueError('budget')
    if not all(np.isfinite(scores)):raise ValueError('invalid scores')
    if len({r['ordinal'] for r in rows})!=len(rows):raise ValueError('duplicate ordinal')
    marked=set();seen=set()
    order=sorted(range(len(rows)),key=lambda i:(-scores[i],rows[i]['ordinal']))
    for i in order:
        if scores[i]<threshold:break
        if budget is not None and len(marked)>=budget:break
        h=rows[i]['pixels']
        if h in seen:continue
        seen.add(h);marked.add(i)
    return [{'ordinal':r['ordinal'],'pts':r['pts'],'visual_score':float(s),'send_to_vlm':i in marked}
            for i,(s,r) in enumerate(zip(scores,rows,strict=True))]
