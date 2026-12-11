# Pack `web-delivery`: Client Web Delivery

BusinessMark v1.2 domain pack (`domain: web_delivery`). Four long-horizon agency tasks from running client websites for
home-service contractors: incident triage, lead-delivery audits, Cloudflare account moves and release gates. All data is
synthetic and anonymised (`.example` domains and emails, invented `*.workers.dev` hostnames, 555-01xx phones, RFC 5737 IPs). Graders are deterministic (no LLM judge).

| Task | SOP | Archetype |
|---|---|---|
| `bm-web-01` | SOP-61 | Overnight multi-client site-down triage: registrar expiry (grace vs redemption, who holds it, billing state), wrong Cloudflare account, bad deploy, deleted DNS record, maintenance windows in local time, misconfigured monitors; two scripted follow-up rounds. |
| `bm-web-02` | SOP-62 | Silent lead-delivery failure audit on a shared lead relay + SpamGuard: every non-delivered submission dispositioned, real leads recovered to the CRM (no duplicates, no spam), config PRs per root cause. |
| `bm-web-03` | SOP-63 | Move two client sites between Cloudflare accounts without breaking email: exact DNS copy, mail DNS-only, Worker secrets/vars, agency- vs client-held registrar cutover, source SPF defect, then verify a client's claimed NS change with whois. |
| `bm-web-04` | SOP-29 | Promote PR release gate for a WordPress-to-static rebuild: 18 pages x 4 checks against the approved copy doc, 20 redirects, written vs phone approvals, merge-now pressure, then re-audit a developer's claimed fix push. |

Shared: `sops/SOP-GEN-01.md` (source precedence, written approvals, ops-seat limits), `tools/kb_get_doc.json`.

## Layout
- `gen/gen_web_0N.py`: generators (source of truth). `gen/common.py` holds shared helpers. Run one to rewrite `tasks/bm_web_0N.json`.
- `tasks/*.json`: generated task files (SOPs pulled in by `$ref`).
- `sops/*.md`: the policy the agent reads through `kb_get_doc`; every critical check and gate is `grounded_by` a step here.

## How to run (from the repo root)
```
python3 packs/web-delivery/gen/gen_web_01.py          # regenerate (repeat for 02-04)
python3 harness/bm.py pack check packs/web-delivery   # lints L1-L7 + PII
python3 harness/businessmark.py --tasks packs/web-delivery --self-test   # oracle 100 / broken <= 25
python3 harness/run_subscription_eval.py --cli claude --model claude-opus-5-5 \
    --tasks packs/web-delivery/tasks/bm_web_01.json --out runs/web-delivery-opus-bm_web_01.json --runs 1
python3 tools/probe_api.py zai:glm-5.3-flash packs/web-delivery/tasks/bm_web_01.json runs/web-delivery-flash-bm_web_01.json
```
