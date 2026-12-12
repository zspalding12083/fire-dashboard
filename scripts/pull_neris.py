import json,urllib.request,urllib.parse,sys
U=open(sys.argv[1]).read().strip(); out=sys.argv[2]
def q(layer,where,geom="false",extra=None):
    feats=[];off=0
    while True:
        p={"where":where,"outFields":"*","returnGeometry":geom,"outSR":"4326","f":"json","resultOffset":off,"resultRecordCount":2000}
        if extra:p.update(extra)
        j=json.load(urllib.request.urlopen(f"{U}/{layer}/query?"+urllib.parse.urlencode(p),timeout=120))
        if 'error' in j: raise SystemExit(j)
        feats+=j['features']; 
        if not j.get('exceededTransferLimit') and len(j['features'])<2000: break
        off+=len(j['features'])
    return feats
import os
dep=q(0,"1=1","true"); json.dump(dep,open(f"{out}/neris_departments_us.json","w"))
st=q(1,"state='NY'","true"); json.dump(st,open(f"{out}/neris_stations_ny.json","w"))
print(len(dep),len(st))
