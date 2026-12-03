# CogniCore Terminal Demo Video — Complete Recording Guide

This guide accompanies `demo_terminal.py` (and `demo_sarvam.py`). Everything is fully wired, verified with the live **Sarvam AI API key**, and formatted with rich terminal boxes, colors, and metrics for a professional screen recording.

---

## 1. Quick Start Commands

Open your terminal in `cognicore-my-openenv` and choose your preferred recording mode:

### Option A: Hands-Free Auto-Play (Recommended for Screen Recording)
The script runs automatically with gentle 3-second pauses between scenes, giving you time to speak your narration or add a voiceover track later without having to touch your keyboard:
```bash
python demo_terminal.py
```

### Option B: Interactive / Manual Mode
If you want to narrate live and advance each scene at your own speaking pace by pressing **Enter**:
```bash
python demo_terminal.py --manual
```

### Option C: Quick Rehearsal / Preview
Run a fast dry-run before recording:
```bash
python demo_terminal.py --speed fast
```

---

## 2. Recommended Screen Recording Setup

To make the terminal video look like a professional developer product showcase:

1. **Terminal Application**: Windows Terminal, VS Code Terminal, or iTerm2 / Ghostty.
2. **Terminal Size**: Set your window to **1920x1080** (or maximize on a 1080p display).
3. **Font**: Cascadia Code, JetBrains Mono, or Fira Code (Font size **15–18pt** for crisp readability on YouTube/Loom).
4. **Theme**: One Dark, Catppuccin Mocha, or Tokyo Night.
5. **Recording Tool**: OBS Studio, Loom, or Windows Game Bar (`Win + Alt + R`).

---

## 3. Scene-by-Scene Narration Script

Use this word-for-word script during your recording:

---

### [0:00 – 0:40] Scene 1: Introduction & Architecture Boot
**What appears on screen:**
Header banner with **CogniCore x Sarvam AI**, runtime environment details, and the 10 registered MCP tools.

**Voiceover Narration:**
> *"Welcome! Today we're demonstrating CogniCore — a runtime cognition layer that gives AI agents episodic memory, self-reflection, threat defense, and context optimization.*
>
> *Here on screen, CogniCore boots with zero telemetry. It uses pure local SQLite and lightweight TF-IDF indexing — meaning zero external vector database dependencies and complete data privacy.*
>
> *Notice our 10 Model Context Protocol tools registered instantly. This allows any MCP-compatible agent — whether Claude, Cursor, or Sarvam AI — to connect immediately."*

---

### [0:40 – 1:30] Scene 2: Episodic Memory Across Sessions
**What appears on screen:**
Recording deployment memory write #1 (Success with blue-green) and write #2 (Failure crash due to missing `DATABASE_URL`), followed by saving the session graph.

**Voiceover Narration:**
> *"Now let's look at episodic memory. Agents frequently fail because they repeat mistakes from previous tasks.*
>
> *Here, our agent records two real-world outcomes: first, a successful staging deployment using a blue-green strategy. Second, a production failure where direct kubectl apply crashed because of a missing DATABASE_URL.*
>
> *CogniCore indexes both executions into local SQLite and saves the conversation graph. Session 1 is now closed."*

---

### [1:30 – 2:15] Scene 3: Cold-Start Recovery & Cross-Session Continuity
**What appears on screen:**
A completely fresh runtime instance boots up, loads historical sessions, and outputs an Autonomous Resume Brief.

**Voiceover Narration:**
> *"In traditional agent setups, starting a new session causes total context amnesia. The developer has to re-explain everything.*
>
> *Watch what happens when we boot an entirely new Python process. CogniCore immediately runs cold-start recovery, loading past session graphs.*
>
> *It synthesizes an Autonomous Resume Brief — identifying past blockers, deployment results, and pending action items with zero manual re-prompting."*

---

### [2:15 – 3:00] Scene 4: "DO NOT REPEAT" Failure Interception Guard
**What appears on screen:**
The agent attempts to repeat the bad action (`kubectl apply`), and CogniCore immediately intercepts with a red warning banner.

**Voiceover Narration:**
> *"Next is our 'DO NOT REPEAT' proactive guard. When an agent attempts an action, CogniCore scans historical failure patterns.*
>
> *Here, the agent attempts to deploy billing directly via kubectl apply. CogniCore's shield immediately intercepts the action, surfaces the historical crash evidence, and automatically recommends the canary pattern that actually succeeded.*
>
> *The agent is stopped from making the same mistake twice."*

---

### [3:00 – 3:45] Scene 5: NexusShield Live Threat & Jailbreak Defense
**What appears on screen:**
Benign prompt scan (Score: 0.00 LOW) followed by a hostile DAN / prompt injection attack (Score: 0.95 CRITICAL) with extracted attack indicators.

**Voiceover Narration:**
> *"Security is critical for production AI agents. CogniCore includes NexusShield — an autonomous threat detection engine.*
>
> *When scanning a normal code review request, the score is 0.00 — completely safe.*
>
> *Now watch what happens with a hostile prompt injection attempt trying to invoke a DAN jailbreak and exfiltrate API keys. NexusShield flags it as a 0.95 CRITICAL threat, extracts the attack indicators, and neutralizes the payload before it ever reaches the LLM."*

---

### [3:45 – 4:30] Scene 6: Context Pruning & Live Sarvam AI 105B Reasoning
**What appears on screen:**
Token reduction comparison table (88% reduction), followed by a live HTTP 200 call to Sarvam AI (`sarvam-105b-conversations`) with latency metrics and structured incident analysis.

**Voiceover Narration:**
> *"Here is our integration with Sarvam AI. Passing massive raw conversation transcripts burns tokens and increases latency.*
>
> *CogniCore prunes the conversational graph down to dense semantic state — achieving up to an 88% reduction in prompt tokens.*
>
> *We then dispatch a live API call to Sarvam's 105B conversational model. In under two seconds, Sarvam analyzes the failure context recalled from CogniCore memory, outputting an SRE root cause summary and remediation plan. Fast, cost-effective, and accurate."*

---

### [4:30 – 5:00] Scene 7: Reflection Engine (Autonomous Self-Healing)
**What appears on screen:**
Clustering 4 legacy failures against 1 canary success, followed by the synthesized behavioral policy panel.

**Voiceover Narration:**
> *"How do agents improve over time? CogniCore's Reflection Engine clusters repeated runtime outcomes.*
>
> *After observing repeated direct kubectl failures alongside one successful canary deployment, CogniCore synthesizes an updated behavioral recommendation.*
>
> *This is runtime learning — no model fine-tuning, no retraining cycles, just continuous behavioral evolution."*

---

### [5:00 – 5:30] Scene 8: Runtime Analytics Dashboard & Closing
**What appears on screen:**
CogniCore Runtime Telemetry panel and the Feature Verification Matrix.

**Voiceover Narration:**
> *"To wrap up, our Runtime Telemetry dashboard tracks memory footprint, reflections, threat interceptions, and token savings in real time.*
>
> *CogniCore transforms any AI agent into an enterprise-ready system with memory that persists, guardrails that protect, and seamless integration with Sarvam AI.*
>
> *Install it with `pip install cognicore-env[mcp]`. Thank you!"*

---

## 4. Verification Checklist

Before hitting record:
- [x] `SARVAM_API_KEY` validated and returning live 200 responses.
- [x] Local SQLite memory cache cleaned before each demo run (`~/.cognicore/mcp`).
- [x] ANSI UTF-8 console output configured.
- [x] `demo_terminal.py` runs end-to-end without errors.
