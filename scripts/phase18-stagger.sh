#!/usr/bin/env bash
set -uo pipefail
ok(){ echo "  ✅ $*"; }; bad(){ echo "  ❌ $*"; }
sudo -n true 2>/dev/null || { echo "Ejecutá primero: sudo -v"; exit 1; }
cd ~/homelab
python3 - <<'PY' || { echo "  ❌ falló"; exit 1; }
import os,glob,yaml
os.chdir(os.path.expanduser('~/homelab'))
D={'vaultwarden':180,'guacamole':180,'garraham':180,'web-operaciones':180,
   'nextcloud':420,'immich':420,'filebrowser':420,'ai':720,'speedtest':720}
M={'media':{'jellyfin':180,'sonarr':420,'radarr':420,'prowlarr':420,'qbittorrent':420}}
n=0
for f in sorted(glob.glob('apps/*/*.yaml')):
    app=f.split('/')[1]
    if app not in D and app not in M: continue
    docs=[d for d in yaml.safe_load_all(open(f)) if d]
    ch=False
    for d in docs:
        if d.get('kind')!='Deployment': continue
        name=d['metadata']['name']
        t=M[app].get(name) if app in M else D[app]
        if not t: continue
        s=d['spec']['template']['spec']; ic=s.setdefault('initContainers',[])
        if any(c['name']=='boot-delay' for c in ic): continue
        ic.insert(0,{'name':'boot-delay','image':'busybox:1.36','command':['sh','-c','T=%d; U=$(cut -d. -f1 /proc/uptime); [ "$U" -lt "$T" ] && sleep $((T-U)); exit 0'%t],
                     'resources':{'requests':{'cpu':'1m','memory':'4Mi'},'limits':{'memory':'16Mi'}}})
        ch=True; n+=1; print('  ',app,name,t,'s')
    if ch: yaml.safe_dump_all(docs,open(f,'w'),sort_keys=False,width=200)
print('   deployments modificados:',n)
PY
ADD=()
for a in media vaultwarden guacamole garraham web-operaciones nextcloud immich filebrowser ai speedtest; do
  [ -d apps/$a ] || continue
  git ls-files --error-unmatch apps/$a >/dev/null 2>&1 || { echo "   (apps/$a no está en Git todavía: lo salto)"; continue; }
  kubectl apply --dry-run=server -f apps/$a/ >/tmp/dry18-$a.txt 2>&1 && ADD+=("apps/$a") || { bad "dry-run $a falló: no se publica"; git checkout -- apps/$a; }
done
git add "${ADD[@]}"; git diff --cached --quiet || git commit -qm "arranque escalonado por uptime (boot-delay)"
git push -q && ok "push OK (ArgoCD reinicia esas apps de a poco)"

echo "== Limpieza automática de pods zombis =="
sudo tee /usr/local/bin/lab-zombie-clean >/dev/null <<'B'
#!/bin/bash
/usr/local/bin/k3s kubectl get pods -A --no-headers 2>/dev/null | awk '$4=="Unknown"{print $1" "$2}' | while read ns p; do
  /usr/local/bin/k3s kubectl -n $ns delete pod $p --force --grace-period=0 >/dev/null 2>&1
done
B
sudo chmod 755 /usr/local/bin/lab-zombie-clean
printf '[Unit]\nDescription=Lab: borrar pods Unknown\n[Service]\nType=oneshot\nExecStart=/usr/local/bin/lab-zombie-clean\n' | sudo tee /etc/systemd/system/lab-zombie-clean.service >/dev/null
printf '[Unit]\nDescription=Lab: zombis cada 5 min\n[Timer]\nOnBootSec=3min\nOnUnitActiveSec=5min\n[Install]\nWantedBy=timers.target\n' | sudo tee /etc/systemd/system/lab-zombie-clean.timer >/dev/null
sudo systemctl daemon-reload && sudo systemctl enable --now lab-zombie-clean.timer >/dev/null 2>&1 && ok "timer lab-zombie-clean activo"
