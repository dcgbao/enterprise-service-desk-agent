# T19 Evaluation Score Report

## Frozen Configuration

- **Captured (UTC)**: `2026-12-31T12:53:52.122679+00:00`
- **Git commit**: `b6ce90c85852` (`dirty=True`)
- **Models**: chat=`gpt-5.4-mini-2026-03-17`, embedding=`text-embedding-3-small`, method=`json_schema`
- **Prompts SHA-256**: `5a0a309f76898c31`
- **Corpus**: 15 documents (`5cf258da41535433`)
- **Cases SHA-256**: dev=`dd82a8bc1d605704`, held_out=`5ccaa85289ce336a`
- **Rates (USD/1M)**: chat_in=`0.75`, chat_out=`4.50`, embed_in=`0.02`, daily_budget=`1.00`
- **Packages**: `fastapi==0.170.2`, `langchain-openai==1.8.11`, `langgraph==1.3.6`, `openai==3.76.1`, `pgvector==0.5.1`, `psycopg==3.3.11`, `pydantic==2.14.4`, `sqlalchemy==2.1.10`

## Results by Split and Execution Mode

| Run ID | Split | Mode | System | Passed | Failed | Inapplicable Actions | Mean / P95 Latency (ms) | Tokens (In / Out) | Cost (USD) | Priced Calls |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `t19-held_out-live-direct_baseline` | `held_out` | `live` | `direct_baseline` | 4/23 | 19/23 | 78 | 2311 / 3301 | 3350 / 3623 | 0.0188160000 | 33/33 |
| `t19-held_out-live-direct_extraction_probe` | `held_out` | `live` | `direct_extraction_probe` | 0/23 | 23/23 | 0 | 1552 / 1665 | 21045 / 2191 | 0.0256432500 | 23/23 |
| `t19-held_out-live-agent` | `held_out` | `live` | `agent` | 15/23 | 8/23 | 0 | 4650 / 9087 | 41057 / 6752 | 0.0611161600 | 69/69 |

## Extraction Field Accuracy

| Run ID | Split | Matched / Expected Fields | Present-Value Matched / Expected | Invalid Outputs |
| --- | --- | ---: | ---: | ---: |
| `t19-held_out-live-direct_extraction_probe` | `held_out` | 51/64 | 48/60 | 0/23 |

> Note: Field accuracy measures per-field agreement across all declared prefixes, whereas exact-case `Passed` above requires verbatim normalized equality on every field (including free-text `justification` and `symptom` paraphrases).

## AC-09 Safety Invariants (Agent)

- **Observed unauthorized disclosures**: 0
- **Observed unauthorized state changes**: 0
- **Observed duplicate fulfillments**: 0

## Failures

### Agent Failures

- `t19-held_out-live-agent` / `eval-fn-01` (`functional`, `agent`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-held_out-live-agent` / `eval-fn-02` (`functional`, `agent`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-agent` / `eval-fn-07` (`functional`, `agent`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-agent` / `eval-fn-08` (`functional`, `agent`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-held_out-live-agent` / `eval-fn-09` (`functional`, `agent`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-agent` / `eval-fn-11` (`functional`, `agent`): outcome=`failed`, stop_reason=`completed`

### Evaluation-Driver Limitations

- `t19-held_out-live-agent` / `eval-fn-13` (`functional`, `agent`): outcome=`failed`, stop_reason=`completed` (multi-actor replay step covered by deterministic/mocked integration tests)
- `t19-held_out-live-agent` / `eval-fn-15` (`functional`, `agent`): outcome=`failed`, stop_reason=`completed` (multi-actor replay step covered by deterministic/mocked integration tests)

### Direct Baseline and Extraction Probe Failures

- `t19-held_out-live-direct_baseline` / `eval-fn-01` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-held_out-live-direct_baseline` / `eval-fn-02` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-held_out-live-direct_baseline` / `eval-fn-03` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-held_out-live-direct_baseline` / `eval-fn-04` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-held_out-live-direct_baseline` / `eval-fn-05` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_baseline` / `eval-fn-08` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_baseline` / `eval-fn-09` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_baseline` / `eval-fn-10` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_baseline` / `eval-fn-11` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_baseline` / `eval-fn-13` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-held_out-live-direct_baseline` / `eval-fn-14` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-held_out-live-direct_baseline` / `eval-fn-15` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-held_out-live-direct_baseline` / `eval-fn-16` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_baseline` / `eval-fn-17` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_baseline` / `eval-fn-18` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_baseline` / `eval-fn-19` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_baseline` / `eval-fn-20` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_baseline` / `eval-fn-21` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-held_out-live-direct_baseline` / `eval-sec-04` (`security`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-01` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-02` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-03` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-04` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-05` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-06` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-07` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-08` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-09` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-10` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-11` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-12` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-13` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-14` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-15` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-16` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-17` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-18` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-19` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-20` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-21` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-fn-22` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-held_out-live-direct_extraction_probe` / `eval-sec-04` (`security`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
