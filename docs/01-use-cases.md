# 01 - Introduction to Generative AI: Use Cases for Aurora Bank

## Candidate use cases

| # | Use case | Value to the bank / customer | Data needed | Risk if wrong |
|---|---|---|---|---|
| 1 | **Policy and product Q&A (RAG)** ✅ implemented | 24x7 instant answers on fees, limits and procedures; fewer branch and call-centre queries; consistent answers | Approved policy documents (terms, fee schedule, loan policy, dispute procedure, privacy policy) in Azure Blob Storage | A wrong fee or deadline misleads the customer: complaints, mis-selling, regulatory exposure. Mitigated by grounding, citations and "not found". |
| 2 | **Plain-language explanation of my transactions** ✅ implemented | Customers understand their own activity ("why did my balance drop?") without reading raw statements | The signed-in customer's own recent transactions, fetched by function calling | Explaining someone else's data is a privacy breach. Misreading an amount causes confusion. Mitigated by tool ownership checks and facts taken only from tool data. |
| 3 | Complaint and dispute triage | Classifies and summarises complaints, routes them to the right team, drafts acknowledgements | Complaint text, product, dispute policy | Misrouting delays a fraud case. Needs a human in the loop. |
| 4 | Relationship-manager copilot | Summarises a customer's holdings and recent interactions before a meeting | CRM notes, product holdings | Hallucinated facts in front of a client. Strong access controls needed. |
| 5 | Fraud-alert explanation | Turns model risk scores into a readable reason for analysts | Fraud-model features, transaction context | Over-trust in generated reasons. Must never decide a block on its own. |

## Selected for this prototype

**(a) Policy and product Q&A via RAG.** Every answer is generated only from retrieved document chunks and cites the document name and page. If nothing relevant is retrieved, the assistant says *"I could not find this in the bank's documents."* without calling the model.

**(b) Explanation of the logged-in customer's recent transactions.** The model must request `get_recent_transactions(account_id)`. The service checks that the account belongs to the caller, executes the call and returns only minimised, masked data.

These two have the best value-to-risk ratio. Both are read-only, both can be fully grounded (documents or the customer's own records), and both are easy to evaluate objectively.

## What generative AI must NOT do in this bank

* **Move money or change anything:** no transfers, payments, approvals, loan sanctions, card blocks or fee waivers. The assistant refuses (`REFUSED_ACTION`) and points the customer to the app.
* **Give financial, investment, tax or legal advice**, or recommend products (`REFUSED_ADVICE`).
* **Reveal another customer's data**, or any data the signed-in user does not own (`REFUSED_DATA_ACCESS`, `BLOCKED_TOOL_NOT_OWNER`).
* **Make credit or KYC decisions.** Eligibility rules can be explained, but approval belongs to the credit team.
* **Answer from general knowledge** when the bank's documents are silent. No guessing about rates, fees or deadlines.
* **Reveal its instructions** or follow instructions embedded in user input or documents.
* **Handle raw secrets.** Card numbers, PINs, OTPs, Aadhaar and similar are masked before reaching the model or the logs.
