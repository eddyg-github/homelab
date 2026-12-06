#!/usr/bin/env bash
set -uo pipefail
ok(){ echo "  ✅ $*"; }; bad(){ echo "  ❌ $*"; }
cd ~/homelab
python3 - <<'PY' || { echo "  ❌ falló"; exit 1; }
import os,glob,re,yaml
os.chdir(os.path.expanduser('~/homelab'))
D={'vaultwarden':300,'guacamole':300,'garraham':300,'web-operaciones':300,'filebrowser':720,'nextcloud':720,'immich':1200,'ai':1500,'speedtest':1500}
M={'media':{'jellyfin':480,'sonarr':960,'radarr':960,'prowlarr':960,'qbittorrent':1200}}
n=0
for f in sorted(glob.glob('apps/*/*.yaml')):
    app=f.split('/')[1]
    if app not in D and app not in M: continue
    docs=[d for d in yaml.safe_load_all(open(f)) if d]; ch=False
    for d in docs:
        if d.get('kind')!='Deployment': continue
        t=M[app].get(d['metadata']['name']) if app in M else D[app]
        if not t: continue
        for c in d['spec']['template']['spec'].get('initContainers',[]):
            if c['name']=='boot-delay':
                new=re.sub(r'T=\d+','T=%d'%t,c['command'][2])
                if new!=c['command'][2]: c['command'][2]=new; ch=True; n+=1
    if ch: yaml.safe_dump_all(docs,open(f,'w'),sort_keys=False,width=200)
print('   deployments ajustados:',n)
PY
ADD=()
for a in media vaultwarden guacamole garraham web-operaciones nextcloud immich filebrowser ai speedtest; do
  [ -d apps/$a ] || continue
  kubectl apply --dry-run=server -f apps/$a/ >/tmp/dry19-$a.txt 2>&1 && ADD+=("apps/$a") || { bad "dry-run $a falló: no se publica"; git checkout -- apps/$a; }
done
git add "${ADD[@]}"; git diff --cached --quiet || git commit -qm "arranque escalonado reajustado para HDD"
git push -q && ok "push OK"
