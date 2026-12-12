"""Pull NERIS Public Incident Basics for a NERIS dept-id prefix (e.g. FD36111 = Ulster Co NY).
usage: python3 pull_neris_incidents.py FD36111 out.csv"""
import json,urllib.request,urllib.parse,sys,csv,datetime as dt
U="https://lPbcyJOcoLyZmvo6.svcs5.arcgis.com/lPbcyJOcoLyZmvo6/arcgis/rest/services/NERIS%20Public%20Incident%20Basics/FeatureServer/0/query"
pref,out=sys.argv[1],sys.argv[2]; rows=[];off=0
while True:
    p={"where":f"neris_id_dept LIKE '{pref}%'","outFields":"*","returnGeometry":"false","orderByFields":"ObjectId","resultOffset":off,"resultRecordCount":2000,"f":"json"}
    j=json.load(urllib.request.urlopen(U+"?"+urllib.parse.urlencode(p),timeout=180))
    if 'error' in j: raise SystemExit(j)
    f=[x['attributes'] for x in j['features']]; rows+=f; off+=len(f)
    if not f or (not j.get('exceededTransferLimit') and len(f)<2000): break
for r in rows:
    for k in ('call_create','export_date'):
        if r.get(k): r[k]=dt.datetime.fromtimestamp(r[k]/1000,dt.UTC).isoformat()
w=csv.DictWriter(open(out,'w',newline=''),fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
print(len(rows),"rows ->",out)
