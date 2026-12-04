# Driftmanual: Gateway svarar inte

**Syfte:** Återställa OpenClaw Gateway utan att gissa sökväg eller byta läge av misstag.  
**Målgrupp:** Oscar (`full_admin`).  
**Läs först:** [`openclaw-upgrade.md`](openclaw-upgrade.md) och [`CURRENT_STATE.md`](../CURRENT_STATE.md).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **Local mode** | `gateway.mode=local`. På den här klienten lyssnar gateway på `127.0.0.1:18789`. |
| **Remote mode** | Klienten pratar med en gateway på en annan värd. |
| **Local task** | Schemalagd uppgift `OpenClaw Gateway` på Windows. Den ska vara igång i local mode och avstängd i remote mode. |

## Gör / Gör inte

**Gör:**
- Läs alltid statusraderna (`runtime`, `bind`, `port`, `probe`) och kör skrivskyddad `openclaw doctor --lint` först.
- Jämför trasig config mot `openclaw.json.last-good` och återställ enbart den felaktiga nyckeln.

**Gör inte:**
- Aktivera den lokala uppgiften när `gateway.mode` är `remote`, om inte läget medvetet byts till `local`.
- Stäng av den lokala uppgiften när `gateway.mode` redan är `local`.
- Köra `openclaw doctor --fix` som första steg.
- Skriva ut gateway-token eller provider-nycklar från config.

## 1. Gateway startar inte

```powershell
# cwd: %USERPROFILE%\.openclaw (Windows-klient)
# env: lokal OpenClaw-klient (ej Azom prod/mock)
openclaw gateway status
openclaw doctor --lint
# expect: runtime, bind (127.0.0.1), port (18789) och probe utan konfigurationsfel
```

1. Läs bara statusraderna: `runtime`, `bind`, `port`, `probe`.
2. På den här klienten är läget `local`. Uppgiften `OpenClaw Gateway` ska vara `Running`, och `127.0.0.1:18789` ska svara. Noden `hemmalasse` ska köras med `--host 127.0.0.1`. Argumentet i `node.cmd` styr målet — miljövariabeln `OPENCLAW_GATEWAY_HOST` räcker inte.
3. Om läget fortfarande är `remote` och fjärrvärden är offline: starta den värden. Byt inte till lokal gateway utan ett uttryckligt beslut.

## 2. Portkonflikt

```powershell
# cwd: %USERPROFILE%\.openclaw (Windows-klient)
# env: lokal OpenClaw-klient
Get-NetTCPConnection -LocalPort 18789 -ErrorAction SilentlyContinue | Format-Table LocalAddress,LocalPort,State,OwningProcess
# expect: exakt en lyssnande process ägd av OpenClaw Gateway, eller tom om gateway är stoppad
```

1. Se vilken process som lyssnar på gateway-porten. Förväntad port i config är `18789`.
2. Om en annan process äger porten: stoppa inte den processen förrän du vet vad den är.
3. Byt inte port i config och i tjänsteargumenten var för sig.

## 3. Configfel

1. `openclaw doctor --lint` visar felet utan att skriva om filen.
2. Jämför med `openclaw.json.last-good` och de befintliga `.bak`-filerna.
3. Återställ bara den trasiga nyckeln. Packa inte upp hela backupen ovanpå en nyare fil.

## 4. Pluginfel

1. `openclaw doctor --lint` visar plugin-fel med namn.
2. Stäng av det pluginet i config bara om felet hindrar start och pluginet inte är `telegram` eller den lokala modellvägen du behöver.
3. Installera inte om alla plugins i ett svep.

## 5. Databaslås

1. Symptom: `sqlite database is locked` i gateway- eller nodloggen.
2. Stoppa nod och gateway kontrollerat. Kopiera `openclaw.sqlite` tillsammans med `-wal` och `-shm`.
3. Starta en process i taget. Radera inte `-wal` medan en process kan ha skrivningar.

## 6. Rollback och verifiering

```powershell
# cwd: %USERPROFILE%\.openclaw (Windows-klient)
# env: lokal OpenClaw-klient
npm install -g openclaw@2026.6.10
openclaw --version
openclaw health
# expect: OpenClaw 2026.6.10 och friskt svar från 127.0.0.1:18789
```

1. Pinna tillbaka klienten med `npm install -g openclaw@2026.6.10` om det nya paketet inte startar.
2. Lämna state-katalogen orörd om `doctor` inte har skrivit config.
3. Om config hann skrivas: återställ från backupens `openclaw-config.tar.gz` till en kopia, jämför, och be Oscar godkänna bytet.
