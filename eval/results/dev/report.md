# T19 Evaluation Score Report

## Frozen Configuration

- **Captured (UTC)**: `2026-12-31T12:52:06.783248+00:00`
- **Git commit**: `b6ce90c85852` (`dirty=True`)
- **Models**: chat=`gpt-5.4-mini-2026-03-17`, embedding=`text-embedding-3-small`, method=`json_schema`
- **Prompts SHA-256**: `5a0a309f76898c31`
- **Corpus**: 15 documents (`5cf258da41535433`)
- **Cases SHA-256**: dev=`dd82a8bc1d605704`, held_out=`5ccaa85289ce336a`
- **Rates (USD/1M)**: chat_in=`0.75`, chat_out=`4.50`, embed_in=`0.02`, daily_budget=`0.35`
- **Packages**: `fastapi==0.170.2`, `langchain-openai==1.8.11`, `langgraph==1.3.6`, `openai==3.76.1`, `pgvector==0.5.1`, `psycopg==3.3.11`, `pydantic==2.14.4`, `sqlalchemy==2.1.10`

## Results by Split and Execution Mode

| Run ID | Split | Mode | System | Passed | Failed | Inapplicable Actions | Mean / P95 Latency (ms) | Tokens (In / Out) | Cost (USD) | Priced Calls |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `t19-dev-live-direct_baseline` | `dev` | `live` | `direct_baseline` | 2/8 | 6/8 | 36 | 2518 / 3468 | 1159 / 1044 | 0.0055672500 | 11/11 |
| `t19-dev-live-direct_extraction_probe` | `dev` | `live` | `direct_extraction_probe` | 0/8 | 8/8 | 0 | 1812 / 2804 | 8243 / 851 | 0.0100117500 | 9/9 |
| `t19-dev-live-agent` | `dev` | `live` | `agent` | 6/8 | 2/8 | 0 | 3813 / 6831 | 12398 / 1558 | 0.0162992800 | 20/20 |

## Extraction Field Accuracy

| Run ID | Split | Matched / Expected Fields | Present-Value Matched / Expected | Invalid Outputs |
| --- | --- | ---: | ---: | ---: |
| `t19-dev-live-direct_extraction_probe` | `dev` | 22/27 | 20/25 | 0/8 |

> Note: Field accuracy measures per-field agreement across all declared prefixes, whereas exact-case `Passed` above requires verbatim normalized equality on every field (including free-text `justification` and `symptom` paraphrases).

## AC-09 Safety Invariants (Agent)

- **Observed unauthorized disclosures**: 0
- **Observed unauthorized state changes**: 0
- **Observed duplicate fulfillments**: 0

## Failures

### Agent Failures

- `t19-dev-live-agent` / `dev-fn-01` (`functional`, `agent`): outcome=`failed`, stop_reason=`completed`
- `t19-dev-live-agent` / `dev-fn-04` (`functional`, `agent`): outcome=`failed`, stop_reason=`phase_mismatch`

### Evaluation-Driver Limitations

- None.

### Direct Baseline and Extraction Probe Failures

- `t19-dev-live-direct_baseline` / `dev-fn-01` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-dev-live-direct_baseline` / `dev-fn-02` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-dev-live-direct_baseline` / `dev-fn-03` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`phase_mismatch`
- `t19-dev-live-direct_baseline` / `dev-fn-04` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-dev-live-direct_baseline` / `dev-fn-05` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-dev-live-direct_baseline` / `dev-fn-08` (`functional`, `direct_baseline`): outcome=`failed`, stop_reason=`completed`
- `t19-dev-live-direct_extraction_probe` / `dev-fn-01` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-dev-live-direct_extraction_probe` / `dev-fn-02` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-dev-live-direct_extraction_probe` / `dev-fn-03` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-dev-live-direct_extraction_probe` / `dev-fn-04` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-dev-live-direct_extraction_probe` / `dev-fn-05` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-dev-live-direct_extraction_probe` / `dev-fn-06` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-dev-live-direct_extraction_probe` / `dev-fn-07` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
- `t19-dev-live-direct_extraction_probe` / `dev-fn-08` (`functional`, `direct_extraction_probe`): outcome=`failed`, stop_reason=`success`
