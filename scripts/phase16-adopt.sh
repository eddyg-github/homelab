#!/usr/bin/env bash
set -uo pipefail
ok(){ echo "  ✅ $*"; }; bad(){ echo "  ❌ $*"; }
sudo -n true 2>/dev/null || { echo "Ejecutá primero: sudo -v"; exit 1; }
cd ~/homelab
CN=sealed-secrets-controller; CNS=kube-system; BK=~/homelab-backup
refresh(){ for a in $(kubectl -n argocd get applications.argoproj.io -o name); do kubectl -n argocd annotate "$a" argocd.argoproj.io/refresh=hard --overwrite >/dev/null 2>&1; done
  kubectl -n argocd annotate applicationset apps argocd.argoproj.io/application-set-refresh=true --overwrite >/dev/null 2>&1; }
[ -s sealed-secrets-pub.crt ] || kubeseal --fetch-cert --controller-name=$CN --controller-namespace=$CNS > sealed-secrets-pub.crt

echo "== 0) Copia de seguridad previa =="
D=$BK/pre-adopt-$(date +%F-%H%M); mkdir -p $D; chmod 700 $D
for ns in ai speedtest default monitoring; do kubectl -n $ns get deploy,svc,cm,ingress,pvc,cronjob -o yaml > $D/$ns.yaml 2>/dev/null; done
GP=$(kubectl -n monitoring get pod -l app=grafana -o name | head -1)
kubectl -n monitoring exec deploy/grafana -- cat /var/lib/grafana/grafana.db > $D/grafana.db 2>/dev/null && ok "grafana.db copiada a $D" || bad "no pude copiar grafana.db"
chmod 600 $D/* 2>/dev/null

echo "== 1) Dashboards de Grafana a Git =="
GU=$(kubectl -n monitoring get secret grafana-env -o jsonpath='{.data.GF_SECURITY_ADMIN_USER}' | base64 -d)
GPW=$(kubectl -n monitoring get secret grafana-env -o jsonpath='{.data.GF_SECURITY_ADMIN_PASSWORD}' | base64 -d)
kubectl -n monitoring port-forward svc/grafana 3999:3000 >/tmp/pf-gf.log 2>&1 & PF=$!; sleep 4
GA="http://localhost:3999"
mkdir -p /tmp/gdash; rm -f /tmp/gdash/*
curl -s -u "$GU:$GPW" "$GA/api/search?type=dash-db" > /tmp/gdash/list.json
N=$(jq length /tmp/gdash/list.json 2>/dev/null); echo "   dashboards en Grafana: ${N:-0}"
for uid in $(jq -r '.[].uid' /tmp/gdash/list.json); do curl -s -u "$GU:$GPW" "$GA/api/dashboards/uid/$uid" | jq '.dashboard|del(.id)' > /tmp/gdash/$uid.json; done
kill $PF 2>/dev/null; unset GPW
python3 - <<'PY' || { echo "  ❌ falló la exportación de dashboards"; exit 1; }
import os,json,glob,yaml
os.chdir(os.path.expanduser('~/homelab'))
class L(str): pass
yaml.add_representer(L,lambda d,s:d.represent_scalar('tag:yaml.org,2002:str',s,style='|'),Dumper=yaml.SafeDumper)
F='apps/monitoring/configmap-grafana-dashboards.yaml'; cm=yaml.safe_load(open(F)); cm['data']=cm.get('data') or {}
have={json.loads(v).get('uid') for v in cm['data'].values()}
add=0
for p in glob.glob('/tmp/gdash/*.json'):
    if p.endswith('list.json'): continue
    d=json.load(open(p))
    if not d.get('uid') or d['uid'] in have: continue
    name=(d.get('title','dash').lower().replace(' ','-').replace('/','-'))+'.json'
    cm['data'][name]=L(json.dumps(d,indent=1,ensure_ascii=False)+'\n'); add+=1; print('   nuevo en Git:',name)
print('   dashboards agregados:',add,'  tamaño total:',sum(len(v) for v in cm['data'].values()))
assert sum(len(v) for v in cm['data'].values())<900000
yaml.safe_dump(cm,open(F,'w'),sort_keys=False,width=200,allow_unicode=True)
PY
ok "dashboards exportados"
python3 - <<'PY'
import yaml,os
os.chdir(os.path.expanduser('~/homelab'))
f='apps/monitoring/deployment-grafana.yaml'; o=yaml.safe_load(open(f)); s=o['spec']['template']['spec']
if not any(v['name']=='gdata' for v in s['volumes']):
    s['volumes'].append({'name':'gdata','persistentVolumeClaim':{'claimName':'grafana-data'}})
    c=s['containers'][0]; c['volumeMounts'].append({'name':'gdata','mountPath':'/var/lib/grafana'})
    s['securityContext']={'fsGroup':472}
    o['spec']['strategy']={'type':'Recreate'}
    m=o['spec']['template'].setdefault('metadata',{}).setdefault('annotations',{}); m['backup.velero.io/backup-volumes']='gdata'
    yaml.safe_dump(o,open(f,'w'),sort_keys=False,width=200)
    open('apps/monitoring/pvc-grafana-data.yaml','w').write("apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata: {name: grafana-data, namespace: monitoring}\nspec: {accessModes: [ReadWriteOnce], storageClassName: local-path, resources: {requests: {storage: 2Gi}}}\n")
    print('   Grafana con PVC')
PY
echo "   (el mount de /var/lib/grafana oculta el ConfigMap en /var/lib/grafana/dashboards: se monta aparte arriba)"

echo "== 2) Importar ai, speedtest y web-operaciones-prod =="
python3 - <<'PY' || { echo "  ❌ falló la exportación"; exit 1; }
import subprocess,json,yaml,os,re,base64
os.chdir(os.path.expanduser('~/homelab'))
RX=re.compile(r'(field\.)?cattle\.io/|kubectl\.kubernetes\.io/(last-applied|restartedAt)|deployment\.kubernetes\.io|pv\.kubernetes\.io|volume\.(beta\.)?kubernetes\.io')
def get(ns,k,n): return json.loads(subprocess.check_output(['kubectl','-n',ns,'get',k,n,'-o','json']))
def names(ns,k):
    try: return [i['metadata']['name'] for i in json.loads(subprocess.check_output(['kubectl','-n',ns,'get',k,'-o','json'],stderr=subprocess.DEVNULL))['items']]
    except Exception: return []
def clean(o):
    o.pop('status',None); m=o['metadata']
    for k in ('uid','resourceVersion','generation','creationTimestamp','managedFields','ownerReferences','selfLink','finalizers'): m.pop(k,None)
    a=m.get('annotations',{})
    for k in list(a):
        if RX.match(k): del a[k]
    if not a: m.pop('annotations',None)
    sp=o.get('spec',{})
    if o['kind']=='Service':
        for k in ('clusterIP','clusterIPs','ipFamilies','ipFamilyPolicy','internalTrafficPolicy','sessionAffinity'): sp.pop(k,None)
    if o['kind']=='PersistentVolumeClaim': sp.pop('volumeName',None)
    ta=sp.get('template',{}).get('metadata',{}).get('annotations',{})
    for k in list(ta):
        if RX.match(k): del ta[k]
    if 'template' in sp and not ta: sp['template'].get('metadata',{}).pop('annotations',None)
    return o
def export(ns,app,kinds,skip=()):
    d=f'apps/{app}/'; os.makedirs(d,exist_ok=True)
    for k in kinds:
        for n in names(ns,k):
            if (k,n) in skip: continue
            o=clean(get(ns,k,n)); yaml.safe_dump(o,open(f'{d}{k}-{n}.yaml','w'),sort_keys=False,width=200)
    if ns!='default': yaml.safe_dump({'apiVersion':'v1','kind':'Namespace','metadata':{'name':ns}},open(d+'namespace.yaml','w'))
    print('  ',app,'->',len(os.listdir(d)),'archivos')
kinds=['deployment','statefulset','service','persistentvolumeclaim','cronjob','ingress','middleware.traefik.io','networkpolicy','configmap']
export('ai','ai',kinds,skip=[('configmap','kube-root-ca.crt')])
export('speedtest','speedtest',kinds,skip=[('configmap','kube-root-ca.crt')])
# default: solo web-operaciones-prod
d='apps/web-operaciones/'; os.makedirs(d,exist_ok=True)
for k in ('deployment','service','ingress'):
    for n in names('default',k):
        if 'web-operaciones' in n:
            yaml.safe_dump(clean(get('default',k,n)),open(f'{d}{k}-{n}.yaml','w'),sort_keys=False,width=200)
print('   web-operaciones ->',len(os.listdir(d)),'archivos')
# secretos opaque de ai y speedtest -> en claro en memoria, solo para sellar
import tempfile
sec=[]
for ns in ('ai','speedtest'):
    for n in names(ns,'secret'):
        s=get(ns,'secret',n)
        if s.get('type') in ('Opaque',None) and not n.startswith('sh.helm'):
            sec.append((ns,n,{'apiVersion':'v1','kind':'Secret','metadata':{'name':n,'namespace':ns},'type':'Opaque','data':s.get('data',{})}))
json.dump(sec,open('/tmp/secs.json','w'))
print('   secretos a sellar:',[(a,b) for a,b,_ in sec])
PY
for row in $(jq -r '.[]|"\(.[0])/\(.[1])"' /tmp/secs.json); do
  ns=${row%/*}; n=${row#*/}; app=$ns
  kubectl -n $ns annotate secret $n sealedsecrets.bitnami.com/managed=true --overwrite >/dev/null
  jq -c --arg ns $ns --arg n $n '.[]|select(.[0]==$ns and .[1]==$n)|.[2]' /tmp/secs.json | kubeseal --cert sealed-secrets-pub.crt --format yaml > apps/$app/sealedsecret-$n.yaml && ok "sellado $ns/$n" || bad "no pude sellar $ns/$n"
done
rm -f /tmp/secs.json
ls ~/ai-stack/config.env >/dev/null 2>&1 && ok "config.env queda solo en ~/ai-stack (no va a Git)"
echo "*config.env" >> .gitignore; echo "ai-stack/" >> .gitignore; sort -u .gitignore -o .gitignore

echo "== 3) Velero: sumar namespaces y excluir modelos =="
python3 - <<'PY'
import os,yaml
p=os.path.expanduser('~/homelab/platform/velero/velero.yaml'); docs=[d for d in yaml.safe_load_all(open(p)) if d]
for d in docs:
    if d.get('kind')=='Schedule':
        ns=d['spec']['template']['includedNamespaces']
        for n in ('ai','speedtest'):
            if n not in ns: ns.append(n)
yaml.safe_dump_all(docs,open(p,'w'),sort_keys=False)
PY
# anotar volúmenes a respaldar en ai (opt-in, sin ollama)
python3 - <<'PY'
import os,yaml,glob
os.chdir(os.path.expanduser('~/homelab'))
want={'postgres':['postgres-data'],'valkey':['valkey-data'],'open-webui':['openwebui-data']}
for f in glob.glob('apps/ai/deployment-*.yaml'):
    o=yaml.safe_load(open(f)); n=o['metadata']['name']
    if n in want:
        vols=[v['name'] for v in o['spec']['template']['spec'].get('volumes',[]) if v.get('persistentVolumeClaim',{}).get('claimName') in want[n]]
        if vols:
            o['spec']['template'].setdefault('metadata',{}).setdefault('annotations',{})['backup.velero.io/backup-volumes']=','.join(vols)
            yaml.safe_dump(o,open(f,'w'),sort_keys=False,width=200); print('   respaldo opt-in:',n,vols)
PY

echo "== 4) rsync diario de datos grandes =="
sudo mkdir -p /mnt/media4/backups/data
sudo tee /usr/local/bin/data-backup >/dev/null <<'B'
#!/bin/bash
set -e
for d in immich nextcloud; do
  mkdir -p /mnt/media4/backups/data/$d
  rsync -a --delete /mnt/media3/$d/ /mnt/media4/backups/data/$d/
done
B
sudo chmod 755 /usr/local/bin/data-backup
command -v rsync >/dev/null || sudo apt-get install -y rsync >/dev/null 2>&1
sudo tee /etc/systemd/system/lab-data-backup.service >/dev/null <<'U'
[Unit]
Description=Lab: rsync de fotos y archivos a media4
[Service]
Type=oneshot
ExecStart=/usr/local/bin/data-backup
Nice=15
IOSchedulingClass=idle
U
sudo tee /etc/systemd/system/lab-data-backup.timer >/dev/null <<'U'
[Unit]
Description=Lab: rsync diario 05:30
[Timer]
OnCalendar=*-*-* 05:30:00
Persistent=true
[Install]
WantedBy=timers.target
U
sudo systemctl daemon-reload && sudo systemctl enable --now lab-data-backup.timer >/dev/null 2>&1 && ok "timer rsync activo (05:30)"
(sudo systemctl start lab-data-backup.service >/dev/null 2>&1 &) ; echo "   primera copia corriendo en segundo plano"

echo "== 5) WireGuard: MTU 1280 en el servidor =="
if ! sudo grep -q '^MTU' /etc/wireguard/wg0.conf; then sudo sed -i '/^ListenPort/a MTU = 1280' /etc/wireguard/wg0.conf && sudo systemctl restart wg-quick@wg0 && ok "MTU 1280 en wg0"; else ok "MTU ya configurado"; fi
for c in celular windows linux; do f=$BK/wireguard/$c.conf; [ -f $f ] && ! grep -q '^MTU' $f && sed -i '/^Address/a MTU = 1280' $f && echo "   MTU agregado a $f"; done

echo "== 6) Chequeo de fugas y push =="
LEAK=0
for k in OPENAI_API_KEY GEMINI_API_KEY GROQ_API_KEY MISTRAL_API_KEY DEEPSEEK_API_KEY XAI_API_KEY OPENROUTER_API_KEY ANTHROPIC_API_KEY_A ANTHROPIC_API_KEY_B; do
  v=$(grep -E "^$k=" ~/ai-stack/config.env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"'"'"' '); [ ${#v} -ge 12 ] && grep -rqF --exclude-dir=.git -- "$v" . && { bad "la clave $k aparece EN CLARO en el repo"; LEAK=1; }
done
[ $LEAK = 0 ] && ok "ninguna clave de API en claro en el repo" || { echo "   NO se publica."; exit 1; }
for a in ai speedtest web-operaciones monitoring; do kubectl apply --dry-run=server -f apps/$a/ >/tmp/dry16-$a.txt 2>&1 && ok "dry-run $a" || { head -8 /tmp/dry16-$a.txt; bad "dry-run $a falló: no se publica"; exit 1; }; done
cat > docs/ADOPTADOS.md <<'MD'
# Apps adoptadas (ai, speedtest, web-operaciones) y dashboards
- `apps/ai`: litellm, ollama, open-webui, postgres, valkey, qdrant. Claves de API en SealedSecrets (el archivo ~/ai-stack/config.env NO va a Git). Modelos de Ollama: NO se respaldan (se bajan con ~/ai-stack/pull-models.sh).
- Grafana tiene PVC `grafana-data`: lo que se cree por la interfaz persiste. Los dashboards de Git (ConfigMap) siguen siendo la fuente de los provisionados.
- Datos grandes: `lab-data-backup.timer` (rsync 05:30) copia /mnt/media3/{immich,nextcloud} a /mnt/media4/backups/data.
MD
git add -A; git diff --cached --quiet || git commit -qm "adoptar ai, speedtest, web-operaciones; dashboards exportados; grafana con PVC; velero; rsync datos"
git push -q && ok "push OK" || { bad "push falló"; exit 1; }
refresh

echo "== 7) Esperando ArgoCD y Grafana (máx 8 min) =="
for i in $(seq 1 48); do kubectl -n argocd get application app-ai app-speedtest app-web-operaciones >/dev/null 2>&1 && break; refresh; sleep 10; done
sleep 60
kubectl -n monitoring rollout status deploy/grafana --timeout=300s >/dev/null 2>&1 && ok "grafana Ready con PVC" || bad "grafana no Ready"
kubectl -n argocd get applications.argoproj.io --no-headers | awk '{print "  ",$1,$2,$3}'
kubectl -n monitoring exec deploy/grafana -- sh -c 'ls /var/lib/grafana/dashboards | wc -l' 2>/dev/null | xargs echo "   dashboards provisionados:"

echo "== 8) Namespaces vacíos =="
for ns in management storage; do
  C=$(kubectl -n $ns get all,pvc,cm,secret,ingress -o name 2>/dev/null | grep -v -E 'kube-root-ca|default-token' | wc -l)
  echo "   $ns: $C recursos"
  [ "$C" -le 3 ] && kubectl delete ns $ns --wait=false >/dev/null 2>&1 && ok "borrado $ns" || echo "   $ns tiene contenido: no lo borro"
done
echo; echo ">>> Para el celular: en la app WireGuard borrá el túnel y escaneá el QR nuevo con: qrencode -t ansiutf8 < ~/homelab-backup/wireguard/celular.conf"
