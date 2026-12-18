<div align="center">

# OmniSmartHome: A Multimodal Reasoning Benchmark for Smart-Home Agents

[![arXiv](https://img.shields.io/badge/arXiv-2609.32569-b31b1b.svg)](https://arxiv.org/abs/2609.32569)
[![OpenReview](https://img.shields.io/badge/OpenReview-Paper-8c1b13.svg)](https://openreview.net/forum?id=nkWf0oVWBW)
[![Project Page](https://img.shields.io/badge/Project-Page-2563eb.svg)](https://omni-smart-home.github.io/)
[![Demo](https://img.shields.io/badge/Demo-Videos-16a34a.svg)](https://omni-smart-home.github.io/#demos)

**[Jihoo Jung](https://jihoojung0106.github.io/)**<sup>*</sup>&nbsp;·&nbsp;**[Suho Yoo](https://suho-yoo.github.io/)**<sup>*</sup>&nbsp;·&nbsp;**[Jeongsoo Choi](https://choijeongsoo.github.io/)**&nbsp;·&nbsp;**[Hyebin Cho](https://hyebin-c.github.io/)**<br>
**Tae Wook Haam**&nbsp;·&nbsp;**[Hyeonggon Ryu](https://sites.google.com/view/hyeonggonryu)**&nbsp;·&nbsp;**Sumin Park**&nbsp;·&nbsp;**[Joon Son Chung](https://mm.kaist.ac.kr/joon/)**

<sup>*</sup> Equal contribution.

*ICLR 2027*

</div>

---

## ✨ Overview

Everyday requests such as *“Turn that off”*, *“Stop the humming noise”*, or *“Turn on the light on
my right”* leave the intended device implicit. **OmniSmartHome** evaluates whether smart-home
agents can resolve these references from the visual and acoustic context, then carry out the request.
Each episode pairs a spoken request with a scene observation, spatial audio, and an initial home
state. Requests cover five grounding types, four query types, and both feasible and infeasible
goals.

This release provides the simulator and evaluation code for **1,360 synthetic episodes**, with
two agents that share the same ReAct implementation:

- **Vanilla agent** — receives the scene image and audio, then uses smart-home tools to identify
  devices, inspect their attributes, and operate the simulated home.
- **PROME** (**PRO**cedural **M**emory for multimodal **E**vidence gathering) — adds perception
  tools and a procedural memory that guides which evidence to gather next. The release includes
  the Gemini-2.5 Flash and Pro memory tables, before and after the GRPO update.

[![Overview of OmniSmartHome](https://omni-smart-home.github.io/assets/images/overview.webp)](https://omni-smart-home.github.io/#demos)

See the [demo videos](https://omni-smart-home.github.io/#demos) and
[benchmark examples](https://omni-smart-home.github.io/#samples) for the different grounding types.

## 🛠️ 1. Environment

Use **Python 3.13 or later**. Run all commands from the root of this repository.

```bash
python3.13 -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env
```

Set `OPENROUTER_API_KEY` in `.env`. Both the agent and the GOAL judge are called through
[OpenRouter](https://openrouter.ai) using this key. The default agent is
`google/gemini-2.5-flash`; the default judge is `openai/gpt-5-mini`.

Optionally set `OPENAI_API_KEY` for the embeddings used by `get_cluster_doc`, which searches the
Matter cluster documentation. Without it, that tool returns an error and the agent continues
with the remaining tools.

## 📦 2. Dataset

### Synthetic data

Download the benchmark and core assets from
[Google Drive](https://drive.google.com/drive/folders/1VgDksji78LF1RIZvIdaNhLCxJwkq6Isi):

```bash
bash scripts/download_data.sh                    # about 10 GB of downloads
```

For a manual download, extract `benchmark_final.tar.gz` and `tool_cache_final_core.tar.gz`
inside `data/`:

```text
data/
├── benchmark_final/
│   └── <case>/<qt>/<level>/<episode>/
│       ├── episodes_av/<episode>.json    # request, initial home state, media paths, goals
│       └── ss/                          # scene image and audio, including Ambisonics
└── tool_cache_final/
    ├── core/                            # reference images and household information
    └── learned/                         # user-generated perception outputs for PROME
```

The directory names map to the paper's **grounding types** as follows:

| Paper | Grounding cue | Directory |
|---|---|---|
| G0 — Speech | Device named in the spoken request | `c0` |
| G1 — Gesture | Pointing gesture | `c1` |
| G2 — Sound | Sound emitted by the device | `c2` |
| G3 — Space | Direction relative to the speaker | `c3a`, `c3v` |
| G4 — User identity | Speaker identity and household profile | `c4` |

The **query-type directory numbers differ from the paper's numbering**:

| Paper | Request | Directory |
|---|---|---|
| Q1 | State inquiry | `q1` |
| Q2 | Explicit device control | `q3` |
| Q3 | Workflow scheduling | `q4` |
| Q4 | Implicit intent | `q2` |

Feasible episodes use `easy`, `mid`, and `hard` level directories; infeasible episodes use
`infeasible`. PROME additionally requires perception outputs that you generate yourself, as
described below.

### Real-world data

Coming soon.

## 🚀 3. Vanilla agent

The vanilla agent receives the image and audio on its first turn and interacts with the home
through the base smart-home tools. Run a small subset first, or evaluate the full synthetic split:

```bash
# A small subset: G2 Sound, Q1 State inquiry and Q2 Explicit device control
CASES=c2 QTS="q1 q3" PER_LEVEL=2 bash run_vanilla.sh

# All 1,360 synthetic episodes with Gemini-2.5 Flash
bash run_vanilla.sh

# Change the agent model
MODEL=google/gemini-2.5-pro bash run_vanilla.sh
```

The agent must support both image and audio inputs. Agent decoding defaults are **temperature
0.6**, **seed 42**, and **at most 20 ReAct steps**.

### Run options

The same options apply to `run_vanilla.sh` and `run_prome.sh` unless marked otherwise.

| Variable | Default | Meaning |
|---|---|---|
| `MODEL` | `google/gemini-2.5-flash` | Agent model ID |
| `PARALLEL` | `8` | Number of concurrent episodes |
| `CASES`, `QTS`, `LEVELS` | all | Space-separated directory names to evaluate |
| `PER_LEVEL` | all | First N episodes in each selected `<case>/<qt>/<level>` |
| `JUDGE_MODEL` | `openai/gpt-5-mini` | GOAL judge for Q1 and infeasible requests |
| `DEFER_JUDGE` | `0` | Set to `1` to skip judge calls and report those GOAL scores as pending |
| `REASONING` | provider default | OpenRouter reasoning options as JSON, e.g. `'{"enabled": true}'` |
| `SEED` | `42` | Decoding seed |
| `EPISODE_TIMEOUT` | `2400` | Time limit per episode, in seconds |
| `DATA_ROOT` | `data` | Benchmark and tool-cache location |
| `RUN` | `vanilla` / `prome_grpo` | Result subdirectory; PROME's default follows the selected table |
| `API_BASE` | `https://openrouter.ai/api/v1` | OpenAI-compatible endpoint; its key is read from `OPENROUTER_API_KEY` |
| `TABLE` | `grpo` | PROME only: `grpo` or `prior` |
| `STATE_POLICY` | model-specific table | PROME only: explicit path to a policy table |

## 🧠 4. PROME

PROME augments the agent with two components:

1. **Perception tools** provide evidence about speech, sounds, people, gestures, and identity.
2. **Procedural memory** maps the current lesson and decision state to a distribution over
   grounding actions. At each step until the target is declared, the most likely action is added
   to the agent's prompt as a `[GROUNDING HINT]`. The agent interprets the evidence and executes
   the request through the simulator tools.

### Perception models

**Generate the perception outputs yourself before running PROME.** Run the following models and
save their per-episode predictions in `data/tool_cache_final/learned/`. Pre-computed perception
outputs are not distributed with this release.

| Tool | Model |
|---|---|
| `asr` | Whisper large-v3 |
| `estimate_doa` | OpenVocabularySELD |
| `people_detection` | Keypoint R-CNN |
| `estimate_pointing` | RTMW |
| `estimate_head_pos` | DirectMHP |
| `match_face` | DINOv2 |
| `verify_speaker` | WavLM |

The tools serve these model predictions. `run_prome.sh` refuses to start when a selected episode
has no pre-computed perception record.

### Run PROME

```bash
# Cost prior + one GRPO update, with the table for Gemini-2.5 Flash
bash run_prome.sh

# Gemini-2.5 Pro with its own table
MODEL=google/gemini-2.5-pro bash run_prome.sh

# Prior-only table, before the GRPO update
TABLE=prior bash run_prome.sh

# A small subset with PROME
CASES=c2 QTS="q1 q3" PER_LEVEL=2 bash run_prome.sh
```

The released memory files are:

| Path | Content |
|---|---|
| `memory/<model>/policy_grpo.json` | Cost prior + one GRPO update on training rollouts |
| `memory/<model>/policy_prior.json` | Policy before the GRPO update |
| `memory/lesson_registry.json` | Grounding lessons describing different situations |
| `memory/lesson_assignments.jsonl` | Lesson assignments for all 1,360 synthetic evaluation episodes |

Here `<model>` is `gemini-2.5-flash` or `gemini-2.5-pro`. To use one of these tables with another
backbone, set `MODEL` and explicitly select a table, for example
`STATE_POLICY=memory/gemini-2.5-flash/policy_grpo.json`.

Each PROME trajectory records the injected hints in `agent_events`: `state_hint_text` contains
the text shown to the model, and `state_hint` records the policy decision.

## 📊 5. Evaluation

The run scripts print scores after evaluation. To score saved trajectories again:

```bash
# Vanilla agent
python scripts/score.py results/vanilla/google_gemini-2.5-flash

# PROME with the GRPO table
python scripts/score.py results/prome_grpo/google_gemini-2.5-flash

# Include individual episode results
python scripts/score.py results/vanilla/google_gemini-2.5-flash --per-episode
```

Two metrics are reported independently:

- **GROUND** — whether the final `declare_target_device` call identifies an accepted target for
  the episode. For an absent target or a non-actuator, the correct declaration is `"none"`.
- **GOAL** — whether the request is handled correctly. Control and scheduling tasks are checked
  against the simulator outcomes; Q1 answers and infeasible-request responses use the LLM judge.

Scores aggregate **saved episode results**. A missing declaration fails GROUND, and recorded
errors or timeouts count as failed GOALs. With `DEFER_JUDGE=1`, pending episodes remain in the
GROUND denominator and are excluded from GOAL until judged. Check the reported episode count
against the intended run size: missing result files are not included in the tally.

### Outputs and resuming

Each episode starts its own simulator and writes a JSON trajectory containing `steps`,
`tools_invoked`, and `evaluation_result`:

```text
results/<run>/<model>/<case>/<qt>/<level>/<episode>/<model>/<episode>.json
```

Model IDs replace `/` and `:` with `_` in directory names. Default run names are `vanilla`,
`prome_grpo`, and `prome_prior`. Re-running a script skips episodes with an existing result.
An episode that exceeds `EPISODE_TIMEOUT` receives a failure record; delete that record to
retry it.

## 🗂️ Code layout

| Path | Content |
|---|---|
| `run_vanilla.sh`, `run_prome.sh` | Agent launchers |
| `scripts/` | Data download, evaluation specs, episode execution, and scoring |
| `src/simulator/` | Matter-style smart-home simulator |
| `src/agents/strategies/react_agent.py` | ReAct loop, multimodal inputs, and memory hints |
| `src/agents/tools.py` | Smart-home and perception tools |
| `src/agents/memory/` | PROME decision state and policy runtime |
| `src/agents/providers/` | OpenAI-compatible model client |
| `src/pipelines/episode_evaluation/` | Episode runner and query-specific evaluators |
| `prompts/` | Agent and judge prompts |
| `memory/` | Released PROME tables and lesson assignments |
| `docs/clusters/` | Matter cluster documentation |

## 📖 Citation

```bibtex
@inproceedings{jung2026omnismarthome,
  title={OmniSmartHome: A Multimodal Reasoning Benchmark for Smart-Home Agents},
  author={Jihoo Jung and Suho Yoo and Jeongsoo Choi and Hyebin Cho and Tae Wook Haam and Hyeonggon Ryu and Sumin Park and Joon Son Chung},
  booktitle={The Fifteenth International Conference on Learning Representations},
  year={2027},
  url={https://openreview.net/forum?id=nkWf0oVWBW}
}
```
