# Vantasm Guardian

Keeps AI access to the phone working without the operator troubleshooting it. It is separate from Surgeon, uses only
Python's standard library, and needs no AI, tunnel or Surgeon to run.

## Install or update (Termux, once)

    d=$(mktemp -d) && git clone -q --depth 1 -b feat/vantasm-guardian https://github.com/lokivelli316/Lokivellis-vantasm $d && bash $d/guardian/install.sh

Undo: `bash ~/.forge-surgeon/guardian/install.sh --uninstall`

It does not touch config.json, credentials, receipts, Surgeon's source or any other service. Replaced command files are backed up first.

## Commands

| Command | Does |
|---|---|
| `vantasm launch` | Repair whatever is broken, connect, supervise, then start the rest of the pack |
| `vantasm status` | All 22 layers as last checked |
| `vantasm doctor` | Fresh full check. Changes nothing |
| `vantasm repair` / `recover` | Repair now / same, and forget recent failed attempts |
| `vantasm upgrade SOURCE [--ref B]` | Staged, tested with a real authenticated call, then swapped in; rolls back by itself |
| `vantasm rollback` | Back to the previous verified Surgeon |
| `vantasm debug status\|history\|report` | Findings, incidents and repairs, HTML/MD/JSON report |
| `vantasm mode automatic\|manual\|diagnostic\|disabled` | How much it may do alone |
| `vantasm credential [copy SEAT]` | List enrolled seats, or put one on the phone's clipboard without showing it |
| `vantasm core ...` | The previous `vantasm`, unchanged |

## What the states mean

- **OPERATIONAL**: an authenticated MCP tool ran through the public tunnel and returned evidence, GitHub names that tunnel, and the Vercel bridge reaches it.
- **CONNECTED_TUNNEL_ONLY**: the tool call works through the tunnel, but publication or the bridge is not proven.
- **LOCAL_ONLY**: the tool call works only on the phone.
- **DOWN**: no authenticated tool call works.

The phone holds no OAuth token for the bridge, so it cannot prove Claude's own sign-in. Only a tool call from Claude proves that.

## Limits it keeps

Never creates, rotates or prints credentials. Never publishes an endpoint that has not passed an authenticated tool call. Never stops a
process it cannot prove is Vantasm's. Repairs have budgets, backoff with jitter, and stop repeating a fix that failed twice under the same conditions.
Android can still kill everything in Termux at once; Termux:Boot restarts it after a reboot, and Termux:API's job scheduler checks every 15 minutes. Both need those apps installed.
