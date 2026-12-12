"""Match NERIS Ulster depts (FD36111*) to NYS DHSES directory by normalized name.
usage: python3 reconcile_ulster.py <data_dir>"""
import pandas as pd,re,sys
d=sys.argv[1]
u=pd.read_csv(f'{d}/neris_departments_ny.csv',dtype={'county_fips':str}); u=u[u.county_fips=='36111']
s=pd.read_csv(f'{d}/nys_dhses_fd_directory_ulster.csv',dtype=str)
ic=pd.read_csv(f'{d}/ulster_incidents_neris_2026.csv',usecols=['neris_id_dept','call_create'])
g=ic.groupby('neris_id_dept').agg(incidents=('call_create','size'),first_call=('call_create','min'),last_call=('call_create','max')).reset_index()
stop={'fire','department','dept','company','co','district','volunteer','vol','inc','hose','no','fd','the','of','1','5','#1'}
def k(x):
    x=x.lower().replace('mount ','mt ').replace('saint ','st ').replace('-',' ')
    return ' '.join(t for t in re.sub(r'[^a-z0-9 ]',' ',x).split() if t not in stop)
over={'Ulster Fire District 1 (Spring Lake Fire Department)':'56045','Ulster Hose Company 5':'56044','Big Indian-Oliverea Fire Department':'56002','Olive Fire Department':'56030'}
s['k']=s['Fire Department Name'].map(k); kk=dict(zip(s.k,s['Fire Department Code']))
u['nys_fdid']=u.name.map(lambda n: over.get(n) or kk.get(k(n)))
u=u.merge(g,left_on='neris_id',right_on='neris_id_dept',how='left').drop(columns='neris_id_dept'); u['incidents']=u.incidents.fillna(0).astype(int)
m=u.merge(s.rename(columns={'Fire Department Code':'nys_fdid','Fire Department Name':'nys_name'})[['nys_fdid','nys_name']],on='nys_fdid',how='outer',indicator='match')
m['match']=m.match.map({'both':'both','left_only':'neris_only','right_only':'nys_only'})
m.to_csv(f'{d}/ulster_departments_reconciled.csv',index=False); print(m.match.value_counts())
