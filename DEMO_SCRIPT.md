# 90-second demo script

Record with Windows Game Bar: click the browser window, press `Win + Alt + R` to start and stop. The file lands in `Videos\Captures`. Start the app first (`streamlit run app.py`), use the local Ollama backend, and ask each question once beforehand so the model is already loaded.

| Time | Say | Do |
| --- | --- | --- |
| 0:00 | "Executives ask data questions in plain English. This agent answers them from one governed table, and it can refuse." | Show the app title. |
| 0:10 | "Which company has the highest ARR? Every answer shows its SQL and its steps." | Ask it. Open **View Generated SQL** and **Agent steps**. |
| 0:30 | "Definitions come from a metrics file, not from the model's guess." | Ask "How is churn rate defined?" and show the definition. |
| 0:40 | "Some question shapes the small local model can't write reliably, so a certified template answers them." | Ask "What share of total ARR comes from the top 5 customers?" and point at the `certified_template` step. |
| 0:55 | "Requests for personal data or changes are refused and logged with a reason code." | Ask "List customers' contact details". Point at the sidebar refusal count. |
| 1:05 | "Names can be masked before any model sees them." | Tick **Mask customer names**, ask "Which company has the highest ARR?", show `Customer-XXXX`. |
| 1:15 | "I measure it. A plain prompt scored 52% on my 25 golden SQL questions and the agent 96%. One question still fails, and I found one that passed for the wrong reason, so I documented both." | Show the scorecard from your latest `python eval_sql.py --agent` run (update these numbers to your latest run). |
| 1:25 | "It tracks tokens and cost, and has a budget cap for cloud models." | Show the sidebar guardrails line. End. |

Tip: practice once without recording. If an answer is slow, cut the pause when you edit, or ask a cached question again (cached answers return instantly).
