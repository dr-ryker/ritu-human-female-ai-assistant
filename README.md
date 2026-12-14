# Ritu — Conversational AI Research Project

**A study in human-like dialogue systems, context-aware persona modeling, and async messaging architecture**

> **⚠️ Educational & Research Purpose Only**
>
> This project is developed **strictly for educational and academic research purposes**. 
> It explores how conversational AI systems can achieve natural, context-aware, 
> human-like dialogue through persona modeling, delayed response simulation, and 
> async messaging architecture. 
>
> **It is NOT intended for:**
> - Deceiving real people or misrepresenting identity
> - Violating any platform's Terms of Service
> - Catfishing, fraud, harassment, or any harmful activity
> - Impersonation or unauthorized account access
>
> By using this code, you agree to use it responsibly and lawfully. 
> The authors assume **no liability** for misuse. See [Ethical Use](#ethical-use--disclaimer).

---

## 📚 What This Project Teaches

This is a **reference implementation** for several interesting CS/ML concepts:

| Concept | What You'll Learn |
|---|---|
| **Persona Prompt Engineering** | How to constrain LLM output with linguistic rules, forbidden tokens, and address mirroring |
| **Post-Processing Guards** | Regex-based validation to enforce language constraints (Bangla script rejection, pronoun filtering) |
| **Human Delay Simulation** | Modeling realistic response timing based on conversation gap analysis |
| **Multi-Bubble Rendering** | Splitting AI responses into natural, Facebook-style message chunks |
| **Debouncing** | Batching rapid-fire user messages before generating a response |
| **Async Messaging Pipeline** | Coordinator pattern: external runtime ↔ serverless AI brain |
| **Cloudflare Workers + KV** | Edge computing with persistent state (serverless, zero-cost tier) |
| **Cookie-Based Session Handling** | (Educational) Understanding HTTP session management |
