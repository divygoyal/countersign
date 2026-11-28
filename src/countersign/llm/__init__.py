"""Model providers behind one small interface.

  anthropic   Claude through the official Anthropic SDK (default: claude-opus-5-5)
  openai      any OpenAI-compatible endpoint (Groq's free tier, NVIDIA NIM, OpenRouter, Ollama)
  rules       no model at all: a scripted Reader for the demo night and a rules-only Clerk
  replay      re-runs the model answers recorded in a trace (no key, byte-identical decisions)

Every call is recorded in the trace with its usage and cost, and a hard budget
(COUNTERSIGN_LLM_BUDGET_USD) trips the kill switch when it is spent.
"""
