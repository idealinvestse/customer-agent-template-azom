# Driftmanual: Uppgradera OpenClaw

**Syfte:** Uppgradera den lokala OpenClaw-klienten på Windows utan att tappa config, workspace eller hemligheter.  
**Målgrupp:** Oscar (`full_admin`), eller den som äger den lokala Windows-klienten.  
**Läs först:** [`CURRENT_STATE.md`](../CURRENT_STATE.md), [`PILOT_OPS.md`](../PILOT_OPS.md) och [`gateway-recovery.md`](gateway-recovery.md). Den här runbooken driftsätter inte Azom på Linux-servern (`/opt/azom-agent`, `/var/lib/azom`) eller i Docker (`/app/.azom-data`).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **Klient** | `openclaw` installerat globalt med npm på Windows-datorn. |
| **State** | `%USERPROFILE%\.openclaw` när `OPENCLAW_STATE_DIR` inte är satt. |
| **Workspace** | Sökvägen i `agents.defaults.workspace` (lokalt `C:\Users\Django\clawd`). |
| **Gateway** | Processen som tar emot kanaler. Här är läget `local`, bind loopback, port `18789`. |

## Gör / Gör inte

**Gör:**
1. Ta backup före paketbyte.
2. Stoppa lokal nod och, när läget är `local`, gateway-processen som håller paketfilerna öppna.
3. Installera en pinad version: `npm install -g openclaw@2026.11.6`.
4. Kör `openclaw --version` och `openclaw doctor --lint`.
5. Starta gateway och nod igen när läget är `local`. Noden ska peka på `127.0.0.1`.

**Gör inte:**
- Köra `openclaw doctor --fix` utan att ha läst vad den vill skriva. Den kan ändra modellkostnader och config.
- Aktivera den lokala Gateway-uppgiften när config säger `gateway.mode=remote`.
- Lämna den lokala uppgiften avstängd när läget är `local`. Den ska vara igång efter uppgraderingen.
- Driftsätta Azom, pusha git eller skicka kundmejl.
- Läsa eller kopiera Grok Builds `auth.json`.
- Skriva tokens i rapporten.

## 1. Hitta installationen

```powershell
# cwd: valfri katalog på Windows-klienten
# env: lokal OpenClaw-klient (ej Azom Linux systemd/Docker)
openclaw --version
Get-Command openclaw
node --version
# expect: global npm-shim under %AppData%\Roaming\npm och Node 24 LTS (t.ex. v24.22.3)
```

Kontrollera också `gateway.mode` i state-configen utan att skriva ut tokenfält. På den här datorn är läget `local` och uppgiften `OpenClaw Gateway` ska vara igång.

## 2. Backup

```powershell
# cwd: %USERPROFILE% (Windows-klient)
# env: lokal OpenClaw-klient
$BACKUP_DIR = Join-Path $env:USERPROFILE ("openclaw-backup-" + (Get-Date -Format "yyyy-MM-dd-HHmmss"))
New-Item -ItemType Directory -Force -Path $BACKUP_DIR | Out-Null
openclaw --version > "$BACKUP_DIR\version-before.txt"
openclaw doctor --lint > "$BACKUP_DIR\doctor-before.txt" 2>&1
openclaw gateway status > "$BACKUP_DIR\gateway-before.txt" 2>&1
tar -czf "$BACKUP_DIR\openclaw-agent-state.tar.gz" --exclude=node_modules --exclude='*/node_modules' --exclude=npm --exclude=cache --exclude='*/cache' --exclude=logs --exclude='*/logs' --exclude=tmp --exclude='*/tmp' --exclude=traces --exclude='*/traces' --exclude=backups --exclude='*/backups' -C "$env:USERPROFILE\.openclaw" openclaw.json .env gateway.token gateway.remote.json bot_users.yaml sites.yaml gateway.cmd gateway.vbs node.cmd node.vbs hemmalasse-node-bootstrap.ps1 agents credentials devices identity state plugin-skills workspace
tar --exclude=node_modules --exclude='*/node_modules' --exclude=.git --exclude='*/.git' --exclude=npm --exclude=cache --exclude='*/cache' --exclude=logs --exclude='*/logs' --exclude=tmp --exclude='*/tmp' -czf "$BACKUP_DIR\agent-workspace.tar.gz" -C $env:USERPROFILE "clawd"
tar -tzf "$BACKUP_DIR\openclaw-agent-state.tar.gz" | Select-Object -First 20
# expect: två giltiga tar.gz-arkiv utan node_modules, cache eller loggar
```

State-arkivet innehåller agenternas SQLite-databaser, sessioner och credentials eftersom de ligger under `agents`, `state` och `credentials`. Spara backupen säkert lokalt och dela den inte i klartext.

## 3. Stoppa lokal nod och gateway

Stoppa `node run`-processen från `.openclaw\node.cmd` och den lokala gateway-processen, så att npm kan byta paketfiler.

Starta båda igen när paketbytet är klart och läget är `local`. Noden ska ha `--host 127.0.0.1` i `node.cmd`. Starta inte gateway om läget är `remote`.

## 4. Uppgradera

```powershell
# cwd: %USERPROFILE% (Windows-klient, upphöjd shell om tjänsten uppdateras)
# env: lokal OpenClaw-klient
nvm install 24.22.3 64
nvm use 24.22.3
npm install -g openclaw@2026.11.6
node --version
openclaw --version
# expect: Node v24.22.3 (eller nyare i 24 LTS) och OpenClaw 2026.11.6
```

När läget är `local`, uppdatera den hanterade tjänsten från samma nvm-installation:

```powershell
# cwd: %USERPROFILE% (upphöjd PowerShell för System32\Tasks)
# env: lokal OpenClaw-klient
openclaw gateway install --force --port 18789 --runtime node --runtime-path "$env:NVM_HOME\nodejs\node.exe"
# expect: Gateway-tjänsten installerad och startad på 127.0.0.1:18789
```

Ett vanligt medium-token från samma användare får `Access is denied` mot uppgiftens XML i `System32\Tasks`. Kör inte kommandot som en annan användare — ägaren uppdaterar definitionen med sitt upphöjda token.

## 5. Doctor och status

```powershell
# cwd: %USERPROFILE% (Windows-klient)
# env: lokal OpenClaw-klient
openclaw doctor --lint
openclaw gateway status
openclaw health
# expect: doctor --lint grön utan skrivning; health svarar från 127.0.0.1:18789
```

`--lint` är skrivskyddad. I `local` ska `health` svara mot `127.0.0.1:18789`. Timeout mot en fjärr-gateway är ett värdproblem — byt inte läge för att tysta den.

## 6. Verifiering

- Version är `2026.11.6`.
- Workspace-filerna `SOUL.md` och `AGENTS.md` finns kvar.
- Telegram, Messenger och dashboard markeras `BLOCKED` om gateway-värden är offline.
- Modelltest utan fallback körs bara efter uttryckligt ja; annars `BLOCKED`.
- Inga tokens i den skrivna rapporten.

## 7. Rollback

```powershell
# cwd: %USERPROFILE% (Windows-klient)
# env: lokal OpenClaw-klient
npm install -g openclaw@2026.6.10
openclaw --version
# expect: OpenClaw 2026.6.10
```

Återställ inte state-arkivet ovanpå en nyare config om du inte först har jämfört filerna. Dokumentera läget i stället för att packa upp blint. Azom på `/opt/azom-agent` uppgraderas inte av de här kommandona.
