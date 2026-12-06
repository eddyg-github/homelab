#!/usr/bin/env bash
set -uo pipefail
ok(){ echo "  ✅ $*"; }; bad(){ echo "  ❌ $*"; }
cd ~/homelab
refresh(){ for a in $(kubectl -n argocd get applications.argoproj.io -o name); do kubectl -n argocd annotate "$a" argocd.argoproj.io/refresh=hard --overwrite >/dev/null 2>&1; done
  kubectl -n argocd annotate applicationset apps argocd.argoproj.io/application-set-refresh=true --overwrite >/dev/null 2>&1; }

echo "== 1) ai: conservar volumeName, exportar PV y StorageClass =="
python3 - <<'PY' || bad "falló el ajuste de ai"
import os,json,subprocess,yaml,glob
os.chdir(os.path.expanduser('~/homelab'))
def kj(*a): return json.loads(subprocess.check_output(['kubectl',*a,'-o','json']))
pvs=set(); scs=set()
for f in glob.glob('apps/ai/persistentvolumeclaim-*.yaml'):
    o=yaml.safe_load(open(f)); live=kj('-n','ai','get','pvc',o['metadata']['name'])
    if live['spec'].get('volumeName'): o['spec']['volumeName']=live['spec']['volumeName']; pvs.add(live['spec']['volumeName'])
    if live['spec'].get('storageClassName'): scs.add(live['spec']['storageClassName'])
    yaml.safe_dump(o,open(f,'w'),sort_keys=False,width=200)
for pv in pvs:
    o=kj('get','pv',pv); m=o['metadata']
    for k in ('uid','resourceVersion','creationTimestamp','managedFields','finalizers','annotations'): m.pop(k,None)
    o.pop('status',None); cr=o['spec'].get('claimRef')
    if cr: o['spec']['claimRef']={k:cr[k] for k in ('kind','name','namespace','apiVersion') if k in cr}
    yaml.safe_dump(o,open(f'apps/ai/pv-{pv}.yaml','w'),sort_keys=False,width=200); print('   PV',pv)
for sc in scs-{'local-path'}:
    try: o=kj('get','storageclass',sc)
    except Exception: continue
    m=o['metadata']
    for k in ('uid','resourceVersion','creationTimestamp','managedFields','annotations'): m.pop(k,None)
    yaml.safe_dump(o,open(f'apps/ai/storageclass-{sc}.yaml','w'),sort_keys=False,width=200); print('   StorageClass',sc)
PY

echo "== 2) Velero: retención 7 días =="
sed -i 's/ttl: 48h0m0s/ttl: 168h0m0s/; s/ttl: 336h0m0s/ttl: 168h0m0s/' platform/velero/velero.yaml
grep -n -E '^\s+ttl: [0-9]+h' platform/velero/velero.yaml | tail -1

echo "== 3) ApplicationSet: no pisar réplicas =="
python3 - <<'PY'
import yaml,os
os.chdir(os.path.expanduser('~/homelab')); p='bootstrap/appset-apps.yaml'; o=yaml.safe_load(open(p)); s=o['spec']['template']['spec']
ig=s.setdefault('ignoreDifferences',[])
if not any(x.get('kind')=='Deployment' for x in ig): ig.append({'group':'apps','kind':'Deployment','jqPathExpressions':['.spec.replicas']})
yaml.safe_dump(o,open(p,'w'),sort_keys=False)
PY
kubectl apply -f bootstrap/appset-apps.yaml >/dev/null && ok "appset actualizado"

echo "== 4) Chequeo de fugas =="
LEAK=0
for k in OPENAI_API_KEY GEMINI_API_KEY GROQ_API_KEY MISTRAL_API_KEY DEEPSEEK_API_KEY XAI_API_KEY OPENROUTER_API_KEY ANTHROPIC_API_KEY_A ANTHROPIC_API_KEY_B; do
  v=$(grep -E "^$k=" ~/ai-stack/config.env 2>/dev/null | head -1 | cut -d= -f2- | tr -d "\"' "); [ ${#v} -ge 12 ] && grep -rqF --exclude-dir=.git -- "$v" . && { bad "$k en claro en el repo"; LEAK=1; }
done
[ $LEAK = 0 ] && ok "sin claves en claro" || { echo "   NO se publica"; exit 1; }

echo "== 5) Dry-run por app (se publican solo las que pasan) =="
ADD=()
for a in ai speedtest web-operaciones monitoring; do
  if kubectl apply --dry-run=server -f apps/$a/ >/tmp/dry17-$a.txt 2>&1; then ok "dry-run $a"; ADD+=("apps/$a")
  else bad "dry-run $a falló (NO se publica):"; grep -v -E 'configured|unchanged|created' /tmp/dry17-$a.txt | head -6 | cut -c1-250; fi
done
cat >> docs/ADOPTADOS.md <<'M'
- Retención de Velero: 7 días. ArgoCD ignora `.spec.replicas` de los Deployments (se puede apagar/encender apps a mano).
M
git add "${ADD[@]}" platform/velero bootstrap docs .gitignore 2>/dev/null
git diff --cached --quiet || git commit -qm "publicar dashboards, speedtest, web-operaciones, ai (si pasa), velero 7d, appset sin replicas"
git push -q && ok "push OK" || { bad "push falló"; exit 1; }
refresh; sleep 90
echo "== 6) Resultado =="
kubectl -n argocd get applications.argoproj.io --no-headers | awk '{print "  ",$1,$2,$3}'
kubectl -n monitoring rollout status deploy/grafana --timeout=240s >/dev/null 2>&1 && ok "grafana Ready" || bad "grafana no Ready"
echo "   dashboards provisionados: $(kubectl -n monitoring exec deploy/grafana -- ls /var/lib/grafana/dashboards 2>/dev/null | wc -l) (esperado: 12)"
kubectl -n monitoring get pvc grafana-data 2>&1 | tail -1
