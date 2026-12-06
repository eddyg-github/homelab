#!/usr/bin/env bash
set -uo pipefail
ok(){ echo "  ✅ $*"; }; bad(){ echo "  ❌ $*"; }
cd ~/homelab
python3 - <<'PY' || { echo "  ❌ falló"; exit 1; }
import os,json,yaml,hashlib
os.chdir(os.path.expanduser('~/homelab'))
class L(str): pass
yaml.add_representer(L,lambda d,s:d.represent_scalar('tag:yaml.org,2002:str',s,style='|'),Dumper=yaml.SafeDumper)
F='apps/monitoring/configmap-grafana-dashboards.yaml'; cm=yaml.safe_load(open(F))
def panels(d): return d.get('panels',[])
for key in ('sparky-home.json','host.json'):
    d=json.loads(cm['data'][key]); ps=panels(d)
    if any('stackport' in json.dumps(p) for p in ps): print('  ',key,'ya tiene stackport'); continue
    ds=next((p['datasource'] for p in ps if p.get('datasource')),'VictoriaMetrics')
    y=max([p['gridPos']['y']+p['gridPos']['h'] for p in ps if 'gridPos' in p] or [0])
    nid=max([p.get('id',0) for p in ps]+[0])+1
    def P(t,typ,q,x,w,h,u='short',leg=''):
        global nid
        p={'id':nid,'type':typ,'title':t,'datasource':ds,'gridPos':{'x':x,'y':y,'w':w,'h':h},
           'fieldConfig':{'defaults':{'unit':u},'overrides':[]},'targets':[{'expr':q,'legendFormat':leg,'refId':'A'}]}
        nid+=1; return p
    new=[P('StackPort activo','stat','lab_docker_container_running{name=~".*stackport.*"}',0,6,4),
         P('LocalStack activo','stat','lab_localstack_up',6,6,4),
         P('StackPort CPU %','timeseries','lab_docker_container_cpu_percent{name=~".*stackport.*"}',12,6,6,'percent','{{name}}'),
         P('StackPort memoria','timeseries','lab_docker_container_memory_bytes{name=~".*stackport.*"}',18,6,6,'bytes','{{name}}')]
    d['panels']=ps+new; d['version']=d.get('version',1)+1
    cm['data'][key]=L(json.dumps(d,indent=1,ensure_ascii=False)+'\n'); print('  ',key,'+4 paneles')
yaml.safe_dump(cm,open(F,'w'),sort_keys=False,width=200,allow_unicode=True)
g='apps/monitoring/deployment-grafana.yaml'; o=yaml.safe_load(open(g))
o['spec']['template'].setdefault('metadata',{}).setdefault('annotations',{})['checksum/dashboards']=hashlib.sha256(str(cm['data']).encode()).hexdigest()[:12]
yaml.safe_dump(o,open(g,'w'),sort_keys=False,width=200)
PY
kubectl apply --dry-run=server -f apps/monitoring/ >/tmp/dry20.txt 2>&1 && ok "válido" || { head -6 /tmp/dry20.txt; bad "dry-run falló: no se publica"; exit 1; }
git add apps/monitoring; git diff --cached --quiet || git commit -qm "dashboards: stackport y localstack"
git push -q && ok "push OK (Grafana se reinicia, tarda ~1 min)"
