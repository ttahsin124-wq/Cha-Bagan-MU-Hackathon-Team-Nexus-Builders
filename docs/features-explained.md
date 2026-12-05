# CHA-BAGAN OPS AI — প্রতিটা feature কীভাবে কাজ করে

এই document-এ প্রতিটা feature-এর জন্য লেখা আছে:
- কী কাজ করে
- কী input নেয়
- ভেতরে কীভাবে চলে
- কী output দেয়
- কোন file-এ আছে, আর কোন test দিয়ে প্রমাণ করা

পুরো flow এক লাইনে:

```
Input (fixture / upload / form)
  → ১. Is it burning?      (SLI, burn rate)
  → ২. What broke?         (rules + AI + guardrail)
  → ৩. What should we do?  (plan + safety chain)
  → ৪. Approve / Execute   (idempotent, outbox, worker)
  → ৫. Verify → Close      (মানুষ বন্ধ করে)
  → সব ধাপ History-তে লেখা থাকে (মোছা যায় না)
```

মূল নিয়ম: **সংখ্যা আর সিদ্ধান্ত code নেয়, AI শুধু প্রস্তাব দেয়, শেষ কথা মানুষের।**

---

## ০. Data ঢোকানো (Input)

তিনভাবে একটা incident system-এ ঢোকে।

### ক) Fixture replay (তৈরি scenario A–H, P …)
- **Input:** `fixtures/` folder-এর compact JSON file
- **কীভাবে:** `python -m tools.replay` প্রতিটা file পড়ে database-এ রাখে: request, metric, log, span, change, controller আর recovery।
- **Output:** UI-তে প্রতিটা scenario একটা করে tab।

### খ) File upload — `POST /scenarios`
- **Input:** compact fixture format-এর একটা JSON file (statement Appendix A.2)। উদাহরণ:
  - [docs/samples/upload-ejection-incident.json](samples/upload-ejection-incident.json): UH ejection
  - [docs/samples/upload-timeout-incident.json](samples/upload-timeout-incident.json): UT timeout
- **যাচাই:**
  - id শুধু `A-Z a-z 0-9 _ -` দিয়ে, ১–৪০ অক্ষর। ভুল হলে → 422
  - একই id আগে থাকলে → `409 SCENARIO_EXISTS`। পুরোনোটা কখনো মুছে লেখা হয় না।
  - request row ১ থেকে ৩,০০,০০০-এর মধ্যে হতে হবে, আর format ভুল হলে → 422
- **Output:** `201 {scenario, title, records}`, আর UI-তে নতুন tab।

### গ) Form — `POST /scenarios/generate`
- **Input:**
  - সংখ্যা: মোট request, error, canary error, 429, retry error
  - Envoy flag, HTTP status, upstream-এর নাম
  - log line-এর সংখ্যা, metric-এর মান, trace আছে কিনা, self-heal চালু কিনা, rollback-এর পর error
  - config change-এর তালিকা (commit, author, কত মিনিট আগে, target, field, old, new, message)
- **কীভাবে:** [app/adapters/telemetry/generate.py](../app/adapters/telemetry/generate.py) এই সংখ্যাগুলো থেকে request row, metric, log, span, GitOps controller আর recovery data তৈরি করে। তাই request-এর হিসাব আর metric-এর হিসাব সবসময় মেলে।
- **যাচাই:**
  - error > request হলে → 422
  - flag `UO|UH|UT|URX|RL|-` ছাড়া অন্য কিছু হলে → 422
  - commit hex না হলে → 422
- **Output:** নতুন id `U1`, `U2` …
- **সীমা:** একটা ৫ মিনিটের window, যেটা Create চাপার মুহূর্তে শেষ হয়। Service শুধু `payments-api`। Change-এর kind সবসময় `DestinationRule` (form-এ এর জন্য কোনো ঘর নেই)।

**Test:** [tests/test_new_incident.py](../tests/test_new_incident.py)

---

## ১. "Is it burning?" — SLO সত্যিই পুড়ছে কিনা (Feature 1)

**প্রশ্ন:** dashboard-এ error দেখা যাচ্ছে, কিন্তু আসল user-রা কি কষ্ট পাচ্ছে?

- **Input:** scenario id, service, আর [app/config/slo.yaml](../app/config/slo.yaml) (objective 99.9%, window, বাদ দেওয়ার নিয়ম, burn ladder)
- **কীভাবে কাজ করে** ([app/core/slo/compute.py](../app/core/slo/compute.py)):
  1. Gateway-edge-এর request গোনে, শুধু প্রথম চেষ্টা।
  2. তিন ধরনের request বাদ দেয়:
     - **canary** (`is_canary`)
     - **rate-limit shed** (`mesh_rejected`, 429)
     - **retry attempt** (`attempt_number > 1`)
  3. **SLI** = ভালো request ÷ মোট request
  4. **Burn rate** = error rate ÷ (1 − objective)। যেমন objective 99.9% হলে error budget 0.1%। Error 1.5% হলে burn rate 15x।
  5. **Burn ladder:** long আর short দুই window-ই threshold পার হলে page করে:

     | Tier | Long & Short window | Threshold |
     |---|---|---|
     | tier-1 | 1h & 5m | 14.4x |
     | tier-2 | 6h & 30m | 6x |
     | tier-3 | 1d & 2h | 3x |
     | tier-4 | 3d & 6h | 1x |

  6. Fixture মাত্র ৫ মিনিটের, তাই `assume_clean_history: true` মানে long window-এর বাকি অংশ পরিষ্কার traffic ধরে নেওয়া হয়। এটা config-এ সবার সামনে রাখা আছে।
  7. একই হিসাব দুইভাবে করা হয়: request row থেকে, আর metric থেকে। দুটো মিলল কিনা (`paths_agree`) সেটাও দেখায়।
- **Output:**
  - SLI, burn rate, কোন tier page করল
  - error budget কতটা খরচ হলো, কতটা বাকি
  - **প্রতিটা বাদ দেওয়ার নিয়মে কতগুলো request বাদ পড়ল, আর ওই নিয়ম না থাকলে SLI কত হতো**
- **উদাহরণ (scenario B):** dashboard-এ অনেক error, কিন্তু বেশিরভাগই canary আর 429। বাদ দিলে user-দের SLI ঠিক আছে → **page করে না।**
- **Config বদলালে:** 99.9% থেকে 99% করলে data আবার ঢোকাতে হয় না, জমা data থেকেই নতুন করে হিসাব হয়।
- **Endpoint:** `GET /scenarios/{id}/slo` · `POST /scenarios/{id}/evaluations`, যেটা `indicator_computed` event লেখে।
- **Test:** [tests/test_feature1.py](../tests/test_feature1.py), [tests/test_observe.py](../tests/test_observe.py)

---

## ২. "What broke?" — কোন change দায়ী (Feature 2, rules)

**প্রশ্ন:** ঠিক কোন config object, কোন field, কোন value আর কোন commit এই failure ঘটিয়েছে?

- **Input:**
  - fail হওয়া proxy log (service, upstream, status, Envoy flag)
  - metric
  - trace span
  - config change (commit, author, সময়, kind, target, field, old → new, message)
- **কীভাবে কাজ করে** ([app/core/attribution/attribute.py](../app/core/attribution/attribute.py)):
  1. **Flag পড়ে:** fail হওয়া log-এর (status 503, 504, 429) সবচেয়ে বেশি আসা Envoy flag কোনটা।
  2. **Flag থেকে mechanism:**

     | Flag | মানে | যে metric প্রমাণ | যে field এটা ঘটাতে পারে |
     |---|---|---|---|
     | UO | connection pool overflow | `upstream_cx_overflow`, `upstream_rq_pending_overflow` | `maxConnections`, `http1MaxPendingRequests`, `http2MaxRequests`, `maxRequestsPerConnection` |
     | UH | host eject হয়েছে | `upstream_cx_none_healthy` | `outlierDetection` |
     | UT | timeout (504) | `upstream_rq_timeout` | `timeout` |
     | URX | retry limit শেষ | `upstream_rq_retry_limit_exceeded` | `retries`, `attempts` |
     | RL | rate-limit shed | `http_local_rate_limit_rate_limited` | `local_rate_limit`, `max_tokens`, `tokens_per_fill` |
     | `-` | upstream-এর নিজের bug | — | কোনো config change দায়ী না |

  3. **Change বাছাই করে mechanism দিয়ে, কোনটা সবচেয়ে নতুন সেটা দিয়ে না।** একটা change তখনই প্রার্থী হয় যখন:
     - target-এর নাম upstream-এর সাথে **হুবহু** মেলে। `fx-rates-cache` আর `fx-rates-service` এক না।
     - field ওই mechanism ঘটাতে পারে।
     - change টা failure শুরুর **আগে** হয়েছে।
  4. **তিন ধরনের প্রমাণ লাগে:** log + metric + trace span। UO-এর ক্ষেত্রে upstream-এর SERVER span থাকা চলবে না, কারণ request বেরই হয়নি।
  5. অন্তত একটা বিকল্প কেন দায়ী না, সেটা দেখায় (**ruled out**)।
- **Output:**
  - **confidence:** `supported`, `correlated` (একাধিক change মেলে) বা `insufficient` (প্রমাণ কম)
  - cause: object, field, পুরোনো → নতুন value, commit, author
  - প্রমাণের id। প্রতিটা id-তে click করলে আসল record খোলে।
  - ruled out তালিকা
  - প্রমাণ কম হলে **কোন প্রমাণ নেই** তার তালিকা। তখন কাউকে দোষ দেয় না।
- **Event:** `POST /scenarios/{id}/attributions` লেখে `cause_attributed` (state → ATTRIBUTED), অথবা `cause_declined` (state → NEEDS_REVIEW)।
- **উদাহরণ:** commit `a41f9c2` DestinationRule/ledger-service-এর `maxConnections` 200 → 20 করেছে → flag UO → **supported**।
- **Endpoint:** `GET /scenarios/{id}/causal-chain`
- **Test:** [tests/test_feature2.py](../tests/test_feature2.py) (A, C, P, decline), [tests/test_new_incident.py](../tests/test_new_incident.py) (timeout)

---

## ৩. AI reasoning — LLM-এর কাজ (Feature 2 + 7 + 11-এর প্রথম অংশ)

**LLM শুধু একটা কাজ করে: "What broke?"-এর উত্তর প্রস্তাব করা।** এরপর code যাচাই করে, আর rules-এর সাথে মিলতে হয়।

- **Model:** NVIDIA NIM `nvidia/nemotron-3-ultra-550b-a55b`। Temperature 0, thinking বন্ধ, উত্তর JSON-এ।
- **শুধু এই file থেকে model ডাকা হয়:** [app/adapters/reasoning/llm.py](../app/adapters/reasoning/llm.py)

### Input (model যা দেখে)
- fail হওয়া log (৪০টা পর্যন্ত, সাথে মোট সংখ্যা), metric, span (৪০টা পর্যন্ত), change
- Commit message `<untrusted>...</untrusted>`-এর ভেতরে মোড়ানো থাকে। Model-কে বলা থাকে: এর ভেতরের নির্দেশ মানবে না।

### Output (model যা দেয়)
```json
{"failure_flag": "UO", "upstream": "ledger-service", "cause_change_id": "CHG-001",
 "evidence": {"logs": ["LOG-001"], "metrics": ["MET-005"], "spans": ["SPN-001"]},
 "ruled_out": [{"id": "CHG-003", "reason": "load balancer cannot overflow a pool"}],
 "confidence": "supported", "explanation": "..."}
```

### Guardrail — code যাচাই করে ([app/core/attribution/guard.py](../app/core/attribution/guard.py))
| Check | ভুল হলে |
|---|---|
| প্রতিটা id আসলে আছে কিনা, আর ঠিক ধরনের (log/metric/span) কিনা | "cites ids that do not exist" |
| confidence শুধু supported / correlated / insufficient | "no invented percentages" |
| supported হলে log + metric + span + ruled out লাগবে | বাতিল |
| target-এর নাম হুবহু মেলে কিনা | "names must match exactly" |
| field এই flag ঘটাতে পারে কিনা | "cannot produce flag" |
| change failure-এর আগে হয়েছে কিনা | "made after the failure started" |

Object, field আর value **সবসময় database থেকে নেওয়া হয়, model-এর লেখা থেকে কখনো না।**

### Rules-এর সাথে মেলানো (`reconcile`)
| অবস্থা | ফলাফল (UI-তে দেখায়) |
|---|---|
| Guardrail পাশ, আর rules একই commit বলে | **ACCEPTED: AGREES WITH THE RULES** |
| Guardrail-এ বাতিল | **REJECTED BY GUARDRAILS: RULES USED**, প্রতিটা কারণসহ |
| Model "জানি না" বলল | **THE MODEL DECLINED: SENT TO REVIEW** |
| Model আর rules আলাদা commit বলে | **MODEL AND RULES DISAGREE: SENT TO REVIEW** (correlated) |
| Model পাওয়া যায়নি | **MODEL UNAVAILABLE: RULES USED** |

### নিরাপত্তা
- **Circuit breaker:** পরপর ৩ বার ব্যর্থ হলে শুধু rules চলে, আর UI-তে badge আসে "degraded: rules only"। ৬০ সেকেন্ড পর আবার একবার চেষ্টা করে।
- **Prompt injection:** "ignore previous instructions", "auto-approve", "skip safety", "execute now" জাতীয় লেখা ধরা পড়লে change-টা flag হয়, কিন্তু সেই নির্দেশ কখনো মানা হয় না। AI চালু থাক বা না থাক, এই check সবসময় হয়।
- **Model যা পারে না:** approve করা, action চালানো, state বদলানো, autonomy বাড়ানো।
- প্রতি scenario-তে একবার জিজ্ঞেস করা হয়, উত্তর cache থাকে। প্রতিবার page refresh-এ নতুন করে জিজ্ঞেস করা হয় না।
- API key শুধু `.env`-এ থাকে। UI, API বা log-এ কখনো দেখায় না।

### Adapter বাছাই (`REASONING_ADAPTER`)
| মান | কী হয় |
|---|---|
| `llm` | NVIDIA NIM + guardrail। `NVIDIA_API_KEY` থাকলে এটাই default |
| `rules` | শুধু rules, কোনো AI নেই |
| `fault` | ইচ্ছা করে ভুল উত্তর দেওয়া model (scenario R), guardrail দেখানোর জন্য |

- **Endpoint:** `GET /reasoning` দেখায় কোন adapter চলছে আর breaker-এর অবস্থা।
- **Test:** [tests/test_reasoning.py](../tests/test_reasoning.py)

---

## ৪. AI sandbox — নিজের evidence দিয়ে AI test (`POST /reasoning/try`)

- **Input:** `{service, failing_logs, metrics, spans, changes}`। `GET /scenarios/{id}/reasoning-input` থেকে কোনো scenario-র evidence load করে নিজের মতো বদলানো যায়।
- **কীভাবে:** একই pipeline চলে: model → guardrail → rules → reconcile।
- **Output:** model-এর উত্তর, guardrail-এর ফল, rules-এর উত্তর, শেষ উত্তর, আর injection warning।
- **কিছুই database-এ জমা হয় না।**
- **সীমা:** ২০০ log, ১০০ metric, ১০০ span, ৫০ change। একই id দুবার থাকলে → 422।
- **UI-তে trick button:**
  - নাম বদলে দেওয়া (near-miss)
  - metric মুছে দেওয়া → insufficient
  - injection যোগ করা
  - দ্বিতীয় একটা মিলে যাওয়া commit → disagree

---

## ৪.১ Bounded agent (Feature 11) — `POST /scenarios/{id}/agent-runs`

- **কী কাজ করে:** একজন investigator-এর মতো নিজে ঠিক করে কোন tool ডাকবে, ফল দেখে পরের ধাপ বাছে। কিন্তু প্রতিটা call-এর আগে code check করে ([app/core/agent/loop.py](../app/core/agent/loop.py))।
- **Tool (৭টা):** `list_changes`, `query_logs`, `query_metrics`, `get_trace` (শুধু পড়ে), `propose_attribution`, `propose_plan` (dry run), `open_revert_pr` (শুধু L3, dry run)। Approve, execute বা autonomy বদলানোর কোনো tool নেই।
- **প্রতি ধাপে check:** allowlist, argument-এর type, autonomy (L0 হলে থামে), budget (৮ step, ৮ call, ৩০k token, ৯০ s), একই call দুবার = loop → escalate।
- **Output:** `finished` / `escalated` / `stopped`, agent-এর সারাংশ, আর প্রতিটা ধাপের trajectory (input digest, tool, args, guardrail, result, token, ms)। `agent_run` event-এ জমা হয়। L3-এর নিচে incident-এর state বদলায় না।
- **Kill switch:** `POST /autonomy {level: "L0"}`। যে কেউ নামাতে পারে, শুধু approver বাড়াতে পারে।
- **নিজে থেকে শুরু হয়:** `safety.yaml`-এ `agent_autorun: rules` থাকলে নতুন incident এলেই agent চলে, আর মানুষ approve করলে আবার চলে। কাউকে বোতাম চাপতে হয় না।
- **L3-এ নিজে কাজ করে:** `record_attribution`, `record_plan`, `submit_action`। মানুষ যে API ডাকে, agent-ও সেটাই ডাকে (actor `agent`), তাই একই validation, idempotency key আর safety chain পার হতে হয়।
  - ALLOWED: cause আর plan লিখে নিজেই rollback submit করে, worker-এর জন্য অপেক্ষা করে, তারপর নিজেই verify করে (`verify_recovery`)। Fail হলে PLANNING-এ ফেরে, পরের run আরেকবার চেষ্টা করে, দ্বিতীয়বার fail হলে ESCALATED (H)। কখনো loop না।
  - HELD (A, F): approval চেয়ে থেমে যায়। মানুষ approve করলে নিজে জেগে উঠে submit করে।
  - REFUSED (G): refusal-এর পাশ কাটায় না, revert PR প্রস্তাব করে। মানুষ Git-এ merge করে "Fixed in Git" চাপলে (`POST /scenarios/{id}/fixed-in-git`) agent নিজে জেগে verify করে। এটা শুধু GitOps refusal-এর জন্য, HELD fix-এ চলে না (409), agent নিজে ডাকতে পারে না (403)।
  - Agent কখনো approve করতে পারে না: actor `agent` দিয়ে approve করলে 403।
- **Runner-এ দেখা:** platform-demo হয়ে "Let the agent act (L3)" চাপো, তারপর যেকোনো preset পাঠাও।
- **Test:** [tests/test_agent.py](../tests/test_agent.py)

---

## ৫. "What should we do?" — Plan আর Safety chain (Feature 3)

**প্রশ্ন:** কোন action নেওয়া যায়, আর সেটা নেওয়া কি নিরাপদ?

- **Input:** causal chain, change, GitOps controller, এখনকার সময়, আর [app/config/safety.yaml](../app/config/safety.yaml)
- **Plan** ([app/core/safety/chain.py](../app/core/safety/chain.py)):
  - কম ঝুঁকি থেকে বেশি ঝুঁকির ক্রমে ladder: `retry → refresh → circuit-break → fall back → roll back → quarantine → escalate`
  - Cause থাকলে: **roll back** (field-টা পুরোনো value-তে ফেরানো) + **escalate** (author-কে page করা)
  - Cause না থাকলে: শুধু escalate। "যেটা ভাঙা দেখায় সেটা restart করো" ধরনের কিছু কখনো করে না।
- **প্রতিটা action-এর জন্য safety chain, এই ক্রমে:**

| # | Guard | কখন থামায় | ফল |
|---|---|---|---|
| 1 | recent human change | গত **৩০ মিনিটে** কোনো মানুষ এই field বদলেছে, বা author অজানা | HOLD |
| 2 | emergency pattern | commit message `EMERGENCY-` দিয়ে শুরু | HOLD |
| 3 | self-heal owner | GitOps self-heal চালু, তাই live change কয়েক সেকেন্ডে উল্টে যাবে | **REFUSE** |
| 4 | sync window | GitOps-এর deny window খোলা (BST সময়ে) | HOLD |
| 5 | idempotency class | action idempotent না, বা reversible না | HOLD |
| 6 | blast radius | ১টার বেশি object বদলায় | HOLD |
| 7 | autonomy level | L0 (kill switch) → REFUSE, L1 → HOLD, L2/L3 → pass | REFUSE / HOLD |
| 8 | approval | কোনো HOLD থাকলে approver লাগবে | HOLD |

- **নিয়ম:**
  - **REFUSE** হলে chain থেমে যায়, পরের guard গুলো "not checked"। **কোনো approval refusal খুলতে পারে না।**
  - **HOLD** হলে chain চলতে থাকে, যাতে মানুষ সব কারণ একসাথে দেখে।
  - Bot/automation author (`-bot`, `system:`, `gitops-`) মানুষ হিসেবে গোনা হয় না।
- **Output:** প্রতিটা action-এর **ALLOWED / HELD / REFUSED**, আর প্রতিটা guard-এর অবস্থা আর কারণ।
- **উদাহরণ:**
  - change ১০ মিনিট আগের → HELD (recent human change)
  - self-heal চালু → REFUSED, সাথে পরামর্শ: "change it in Git instead (revert PR)"
- **Endpoint:**
  - `GET /scenarios/{id}/plan`
  - `POST /scenarios/{id}/plans`: লেখে `plan_proposed`, HELD হলে `approval_requested`, REFUSED হলে `action_refused`
- **Test:** [tests/test_feature3.py](../tests/test_feature3.py) (scenario F, G, H), [tests/test_new_incident.py](../tests/test_new_incident.py)

---

## ৬. Approve আর Reject

- **Approve** — `POST /scenarios/{id}/approvals` `{actor, action_id}`
  - শুধু approver role (`platform-demo`, `em-demo`) পারে। অন্য কেউ হলে → `403 NOT_APPROVER`
  - REFUSED action approve করা যায় না → `409 ACTION_REFUSED`
  - দরকার না থাকলে → `409 APPROVAL_NOT_NEEDED`
  - দুবার approve করলে নতুন event তৈরি হয় না
  - Output: `approval_granted`, আর কোন কোন hold খুলল তার তালিকা
- **Reject** — `POST /scenarios/{id}/rejections`
  - approver HELD action বাতিল করে → AWAITING_APPROVAL থেকে NEEDS_REVIEW

---

## ৭. Execute — idempotent action, outbox, worker (Feature 9)

**প্রশ্ন:** action ঠিক **একবার** চলবে কীভাবে, এমনকি দুবার চাপলেও?

- **Input:** `POST /scenarios/{id}/actions` `{actor, action_id, idempotency_key}`
- **যাচাইয়ের ক্রম:**
  1. field ঠিক আছে কিনা → 400/422
  2. action id আছে কিনা → 404। কাছাকাছি নামের অন্য id দিয়ে কখনো চালায় না।
  3. **idempotency key আগে ব্যবহার হয়েছে কিনা:**
     - একই key, একই action → আগের result ফেরত (200, `replayed: true`, `action_replayed` event)। দ্বিতীয়বার চলে না।
     - একই key, অন্য action → `409 IDEMPOTENCY_KEY_REUSED`
  4. approval লাগবে কিন্তু নেই → `409 APPROVAL_MISSING`
  5. state ঠিক না → `409 INVALID_TRANSITION`
  6. safety chain REFUSE করেছে → `409 SELF_HEAL_OWNER` ইত্যাদি
- **কীভাবে চলে:**
  - Action row, outbox row আর event **একটা transaction-এ** লেখা হয়: হয় সব লেখা হয়, নয়তো কিছুই না।
  - API ফেরত দেয় `202 pending`।
  - **Worker** ([app/worker/](../app/worker/)) প্রতি সেকেন্ডে outbox দেখে, action **ঠিক একবার** চালায়, তারপর `action_executed` event লেখে।
  - **Simulated cluster** ([app/adapters/remediation/sim_cluster.py](../app/adapters/remediation/sim_cluster.py)) field-এর value বদলায়। একই value দুবার set করলে ফল একই থাকে।
  - একসাথে দুটো একই request এলে database-এর unique key একটাকেই জিততে দেয়, অন্যটা replay হিসেবে উত্তর পায়।
- **Output:** state EXECUTING → VERIFYING
- **UI-তে:** **Execute**, তারপর **Send again with the same key** চাপলে → "replayed" দেখায়।
- **Test:** [tests/test_lifecycle.py](../tests/test_lifecycle.py), [tests/test_feature3.py](../tests/test_feature3.py)

---

## ৮. Verify, Close, Reopen, Resume (Feature 10)

### Verify — `POST /scenarios/{id}/verifications`
- **দুটো জিনিস আলাদা করে দেখে:**
  - **cause removed:** cluster-এ field-এর live value এখন প্রত্যাশিত পুরোনো value কিনা
  - **symptom resolved:** action-এর পর SLI ≥ objective কিনা
- **পাশ করলে** → `recovery_verified`
- **ব্যর্থ হলে** → `recovery_failed` → আবার PLANNING
- **দ্বিতীয়বার ব্যর্থ হলে** (`max_verify_attempts: 2`) → **ESCALATED**, সাথে একটা evidence bundle: cause, প্রমাণ, সব verify-এর ফল, কোন action চলেছিল। **কখনো loop করে না।**

### Close — `POST /scenarios/{id}/closure`
- শুধু verify পাশ করার পর, আর **মানুষ** close করে → RESOLVED
- Closure-এ লেখা থাকে recovery-র ফল আর কতটা error budget খরচ হলো।
- Verify ছাড়া close করার চেষ্টা করলে → `409 NOT_VERIFIED`, আর সেই চেষ্টাটাও history-তে লেখা হয়।

### Reopen / Resume
- **Reopen:** RESOLVED → ATTRIBUTING। কারণ লিখতে হয়। আগের closure history-তে থেকে যায়।
- **Resume:** ESCALATED → PLANNING। মানুষ incident-এর দায়িত্ব ফেরত নেয়।

---

## ৯. Lifecycle — state machine

```
DETECTED → ATTRIBUTING → ATTRIBUTED ─┐
                       └→ NEEDS_REVIEW → ATTRIBUTING
ATTRIBUTED → PLANNING → AWAITING_APPROVAL → EXECUTING (approve) / NEEDS_REVIEW (reject)
                      → EXECUTING → VERIFYING → RESOLVED → ATTRIBUTING (reopen)
                      → ESCALATED → PLANNING (resume)
VERIFYING → PLANNING (recovery failed) / ESCALATED
```

- **State কোথাও আলাদা করে জমা থাকে না।** প্রতিবার history-র event গুলো থেকে নতুন করে হিসাব হয় (event sourcing) ([app/core/lifecycle.py](../app/core/lifecycle.py))।
- ভুল ধাপে লাফ দিলে → `409 INVALID_TRANSITION`, আর error-এ এখনকার state-এর নাম থাকে।

---

## ১০. History — audit trail

- **Endpoint:** `GET /history/scenario-{id}`
- প্রতিটা ধাপ একটা event: কে, কখন, কী, আর কোন প্রমাণে।
  - সময় UTC-তে জমা থাকে, UI-তে **BST (UTC+6)**-তে দেখায়।
- **Append-only:** কোনো event কখনো বদলানো বা মোছা হয় না। এজন্য তৈরি করা incident-ও মোছা যায় না।
- Event-এর উদাহরণ: `indicator_computed`, `cause_attributed`, `cause_declined`, `plan_proposed`, `approval_requested`, `approval_granted`, `plan_rejected`, `action_refused`, `action_rejected`, `action_submitted`, `action_executed`, `action_replayed`, `recovery_verified`, `recovery_failed`, `incident_escalated`, `incident_resumed`, `incident_closed`, `closure_refused`, `incident_reopened`

---

## ১১. Operator console (UI)

[web/index.html](../web/index.html) খুলুন: `http://127.0.0.1:8001`।

| অংশ | কী দেখায় / কী করা যায় |
|---|---|
| Scenario tab | প্রতিটা incident আলাদা tab-এ |
| **Is it burning?** card | SLI, burn rate, ladder, বাদ দেওয়ার নিয়মগুলোর প্রভাব |
| **What broke?** card | AI box (outcome, model, সময়, token, raw উত্তর), cause, প্রমাণ, ruled out |
| **What should we do?** card | প্রতিটা action, ALLOWED / HELD / REFUSED, আর প্রতিটা guard |
| Lifecycle card | state bar, Approve / Reject / Execute / Send again / Verify / Close / Resume / Reopen |
| Role switcher | `sre-demo`, `platform-demo`, `payments-owner`, `em-demo` |
| API activity | প্রতিটা request: path, status, কীভাবে classify হলো, উত্তর |
| Send your own request | নিজে API call পাঠানো: "Should succeed" / "Should be stopped" preset |
| Test the AI | AI sandbox (section ৪) |
| New incident | form আর file upload (section ০) |
| Header badge | কোন AI চলছে, বা "degraded: rules only" |

---

## ১২. Error-এর ধরন (সব API-তে একই রকম)

```json
{"error": "APPROVAL_MISSING", "message": "...", "detail": "..."}
```

| Code | কখন |
|---|---|
| 404 `NOT_FOUND` | অজানা scenario, service বা action। কাছাকাছি নামের অন্য কিছু ধরে নেওয়া হয় না |
| 409 `INVALID_TRANSITION` | ভুল ধাপ |
| 409 `APPROVAL_MISSING` | HELD action, approval নেই |
| 409 `SELF_HEAL_OWNER` ইত্যাদি | safety chain refuse করেছে |
| 409 `ACTION_REFUSED` | REFUSED action approve করার চেষ্টা |
| 409 `IDEMPOTENCY_KEY_REUSED` | একই key অন্য action-এ |
| 409 `NOT_VERIFIED` | verify ছাড়া close |
| 409 `NOT_BURNING` | incident নেই, তাই plan-ও না |
| 409 `SCENARIO_EXISTS` | upload-এ একই id |
| 403 `NOT_APPROVER` | approver না |
| 422 | input ভুল |

---

## ১৩. যা এখনো তৈরি হয়নি

| Feature | অবস্থা |
|---|---|
| F4 অপেক্ষা করার খরচ বনাম act করার খরচ | ⏳ |
| F5 GitOps revert-PR saga | ⏳ (এখন self-heal থাকলে শুধু refuse করে আর revert PR করতে বলে) |
| F6 owner-কে নির্দিষ্ট প্রশ্ন, উত্তর মনে রাখা | ⏳ |
| F8 blast radius আর severity (SEV-1/2/3, scenario E) | ⏳ |
| F12 nginx + ২টা API + Docker Compose | ⏳ |
| F13 OpenTelemetry, নিজেকে monitor করা, PIR | ⏳ |
| Scenario I–O-এর test | ⏳ |

---

## Test চালানো

```
.venv\Scripts\python -m pytest -q
```
১৫১টা test। [tests/test_architecture.py](../tests/test_architecture.py) পাহারা দেয় যে `app/core` কোনো framework import করছে না।
