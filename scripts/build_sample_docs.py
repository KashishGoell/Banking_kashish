"""Generate the Aurora Bank policy documents in sample-docs/ (PDF, DOCX and TXT, multi-page).

Run inside a throwaway container (no local Python packages needed):
  docker run --rm -v "${PWD}:/w" -w /w python:3.12-slim sh -c "pip install -q fpdf2==2.8.1 python-docx==1.1.2 && python scripts/build_sample_docs.py"

The content is original, fictional and specific to this project (Aurora Bank) so answers cannot be copied across teams.
"""
from pathlib import Path

from docx import Document
from docx.enum.text import WD_BREAK
from docx.shared import Pt
from fpdf import FPDF

OUT = Path(__file__).resolve().parent.parent / "sample-docs"

SAVINGS = ("Aurora Bank - Savings Account Terms and Conditions (Version 4.2, effective 1 October 2026)", [
"""1. Scope
These terms apply to all Aurora Bank savings accounts: Classic Savings, Basic Savings (zero balance) and Senior Citizen Savings. They should be read together with the Fees and Charges Schedule and the Privacy Policy.

2. Eligibility and opening
Any resident individual aged 18 or above can open a Classic Savings account. Minors aged 10 to 17 may hold an account operated jointly with a parent or legal guardian. Opening an account requires completed KYC: a PAN card and an officially valid address proof such as Aadhaar, passport or voter ID. The minimum opening deposit for a Classic Savings account is INR 1,000. A Basic Savings account can be opened with no deposit.

3. Minimum balance
Classic Savings accounts must maintain a minimum Average Monthly Balance (AMB). The AMB is the sum of the closing balances of each day in a month divided by the number of days in that month.
- Metro and urban branches: INR 5,000
- Semi-urban branches: INR 2,500
- Rural branches: INR 1,000
If the AMB is not maintained, a non-maintenance charge of INR 300 plus GST is applied per month for metro and urban branches, INR 150 plus GST for semi-urban branches and INR 75 plus GST for rural branches. The charge never makes the balance negative. Basic Savings and Senior Citizen Savings accounts have no minimum balance requirement.""",
"""4. Interest
Interest is calculated on the daily closing balance and credited to the account every quarter, in the last week of March, June, September and December. Current rates for Classic Savings are:
- Balance up to INR 1,00,000: 3.00% per annum
- Balance above INR 1,00,000 and up to INR 10,00,000: 3.50% per annum
- Balance above INR 10,00,000: 4.00% per annum
Senior Citizen Savings accounts (customers aged 60 or above) earn an additional 0.50% per annum on every slab. Rates may change; changes are notified at least 30 days in advance by SMS and in the mobile app.

5. Withdrawals and transfers
Classic Savings customers may withdraw cash at any branch or ATM. Basic Savings accounts allow four free cash withdrawals per month (branch and ATM combined); further withdrawals are not permitted in the same month. Online transfers by NEFT, RTGS and IMPS are available through the app and internet banking within the daily limits shown in the app. A withdrawal or transfer that exceeds the available balance is declined; Aurora Bank does not offer overdrafts on savings accounts.

6. Debit card
Every Classic Savings account receives a Classic debit card. Card fees, limits and international usage are described in the Fees and Charges Schedule.""",
"""7. Dormant and inoperative accounts
An account with no customer-initiated transaction for 24 months is classified as inoperative (dormant). Interest continues to be credited to a dormant account. To reactivate it, the customer submits a reactivation request with fresh KYC at any branch or through video KYC in the app; no fee is charged for reactivation. Balances unclaimed for 10 years are transferred to the regulator's depositor education fund and remain claimable by the customer.

8. Nomination
Customers can nominate one individual for each account at opening or at any time later through the app. Nomination is strongly recommended because it allows the balance to be settled quickly with the nominee.

9. Closing an account
Accounts closed within 14 days of opening are closed free of charge. Accounts closed after 14 days and within 12 months of opening attract a closure charge of INR 500 plus GST. There is no closure charge after 12 months.

10. Statements and communication
E-statements are emailed monthly free of charge. A physical statement copy requested at a branch costs INR 100 per statement. Customers must report any discrepancy in their statement within 30 days of receiving it.

11. Changes to these terms
Aurora Bank may change these terms with at least 30 days' notice. If a customer does not agree with a change, the account can be closed without any closure charge during the notice period."""])

FEES = ("Aurora Bank - Schedule of Fees and Charges for Retail Customers (effective 1 October 2026; all charges exclusive of 18% GST)", [
"""A. Debit cards
- Classic debit card annual fee: INR 199 (waived in the first year)
- Platinum debit card annual fee: INR 499
- Replacement of lost or damaged card: INR 250
- PIN regeneration through the app: free; at a branch: INR 50
Default daily limits for the Classic card are INR 40,000 for ATM cash withdrawal and INR 1,00,000 for shopping (point-of-sale and online). Platinum card limits are INR 1,00,000 for ATM and INR 3,00,000 for shopping. Customers can lower or raise limits within these caps in the app.

B. ATM usage in India
- Aurora Bank ATMs: first 5 transactions per month free (financial and non-financial), then INR 21 per financial transaction and INR 8.50 per non-financial transaction.
- Other banks' ATMs: first 3 transactions per month free in the six metro cities and first 5 elsewhere, then INR 21 per financial transaction.
- Transaction declined at an ATM due to insufficient balance: INR 25.""",
"""C. International usage
International usage must be enabled in the app before a card is used abroad or on foreign websites. It is disabled by default for new cards.
- Foreign currency markup on overseas card transactions (shopping, online or point-of-sale in a foreign currency): 3.5% of the transaction amount.
- Cash withdrawal at an ATM abroad: INR 125 per withdrawal plus the 3.5% foreign currency markup.
- Balance enquiry at an ATM abroad: INR 25.
- Dynamic currency conversion (paying in INR at a foreign merchant) carries the merchant's own conversion rate; Aurora Bank recommends paying in the local currency.

D. Fund transfers
- NEFT and RTGS through the app or internet banking: free.
- NEFT at a branch: INR 2 up to INR 10,000; INR 4 above INR 10,000 up to INR 1,00,000; INR 15 above INR 1,00,000.
- RTGS at a branch: INR 25 for INR 2,00,000 to INR 5,00,000; INR 50 above INR 5,00,000.
- IMPS through the app: free up to INR 1,000; INR 5 for INR 1,001 to INR 1,00,000; INR 15 above INR 1,00,000 up to the IMPS limit of INR 5,00,000.
- UPI payments: free.""",
"""E. Cheques
- Cheque book: first 25 leaves per financial year free; additional cheque books INR 4 per leaf.
- Outward cheque returned (cheque you issued bounces for insufficient funds): INR 500 per instance.
- Inward cheque returned (cheque you deposited is returned unpaid): INR 150 per instance.
- Stop payment instruction: INR 100 per cheque through a branch; free through the app.

F. Account services
- SMS alerts: INR 15 per quarter.
- Physical statement copy: INR 100 per statement; e-statements free.
- Balance certificate or interest certificate: first one free each financial year, then INR 100.
- Signature or photo attestation: INR 100.
- Cash deposit at a branch above 4 free deposits per month: INR 50 per deposit.

G. Waivers
Senior Citizen Savings customers receive a 50% waiver on SMS alert charges and branch NEFT charges. Charges for failed transactions caused by a bank or network error are never levied; if one is charged, it is reversed within 7 working days of a complaint."""])

LOAN_PAGES = [
("Aurora Bank - Personal Loan Eligibility and Documentation Policy (Version 3.0, effective 1 September 2026)", """1. Purpose
This policy explains who can apply for an Aurora Bank personal loan, how much can be borrowed and which documents are required. Meeting the criteria does not guarantee approval; every application is assessed by the credit team. The AI assistant and branch staff cannot approve or promise a loan.

2. Who can apply
Salaried applicants must be aged 21 to 60 years at the time of application, earn a minimum net monthly income of INR 25,000, have at least 2 years of total work experience, and have worked at least 1 year with their current employer.
Self-employed applicants must be aged 25 to 65 years, have run the same business for at least 3 years, and show a minimum annual income of INR 4,00,000 in their latest income tax return.
All applicants need a credit score of 700 or above from a recognised credit bureau and must be resident in India."""),
("2. Loan amount, tenure and pricing", """3. Loan amount and tenure
Personal loans range from INR 50,000 to INR 25,00,000. The tenure is 12 to 60 months. The total of all monthly loan instalments (including the new loan) must not exceed 50% of net monthly income; this is called the Fixed Obligation to Income Ratio (FOIR).

4. Interest rate and fees
Interest rates range from 10.75% to 18.00% per annum on a reducing balance, depending on the credit score, income and employer category. The rate is fixed for the whole tenure.
- Processing fee: 1.5% of the loan amount, minimum INR 2,000, plus GST, deducted from the disbursed amount.
- Prepayment or foreclosure within the first 12 months: not allowed.
- Prepayment or foreclosure after 12 months: 3% of the outstanding principal; nil after 36 months.
- Late EMI payment: 2% per month on the overdue instalment.
- EMI bounce charge: INR 500 per instance."""),
("3. Required documents", """5. Documents required
Salaried applicants:
- PAN card (mandatory)
- Aadhaar card, passport or voter ID as identity and address proof
- Salary slips for the last 3 months
- Bank statements for the last 6 months showing salary credits
- Form 16 for the latest financial year
- One recent passport-size photograph
Self-employed applicants:
- PAN card and Aadhaar or passport
- Income tax returns with computation of income for the last 2 years
- Audited balance sheet and profit and loss statement for the last 2 years
- Business proof such as GST registration or a shop and establishment certificate
- Bank statements for the last 12 months

6. Decision and disbursal
A decision is communicated within 3 working days of receiving complete documents. Approved loans are disbursed to the applicant's Aurora Bank account within 2 working days of signing the loan agreement. If an application is declined, the main reason is shared in writing."""),
]

DISPUTE = ("Aurora Bank - Card Transaction Dispute and Unauthorised Transaction Procedure (Version 2.1, effective 1 August 2026)", [
"""1. When to raise a dispute
Raise a dispute if a card transaction on your statement is unauthorised (you did not make it), was charged twice, was charged with the wrong amount, or if you paid for goods or services that were never delivered.

2. Time limits
- Unauthorised or fraudulent electronic transactions must be reported immediately and in any case as soon as you notice them. Your liability depends on how quickly you report (see section 4).
- All other card disputes (duplicate charge, wrong amount, goods not received, cancelled service still charged) must be raised within 60 days of the statement date on which the transaction first appeared. Disputes raised after 60 days cannot be accepted because the card network chargeback window will have closed.

3. How to report
- In the mobile app: Cards > Select card > Report a transaction. This also blocks the card instantly.
- 24x7 phone banking: 1800-000-0000 (toll free).
- At any branch, using dispute form DSP-01.
You receive a complaint reference number by SMS immediately. Keep it for follow-up.""",
"""4. Customer liability for unauthorised transactions
- Reported within 3 working days of receiving the transaction alert: zero liability; the full amount is refunded.
- Reported within 4 to 7 working days: liability limited to the transaction amount or INR 10,000 for Basic Savings accounts, INR 25,000 for other savings accounts, whichever is lower.
- Reported after 7 working days: liability is decided under the bank's board-approved policy after investigation.
- If the loss is due to the customer sharing a PIN, OTP or password, the customer bears the full loss until the transaction is reported.

5. Provisional credit and resolution
For eligible unauthorised transactions, Aurora Bank credits the disputed amount to your account as a provisional (shadow) credit within 10 working days of your report. The dispute is resolved and the customer informed within 90 days. If the investigation shows the transaction was genuine, the provisional credit is reversed with 7 days' notice.

6. Documents
For disputes above INR 50,000 or any fraud involving a stolen card, attach a copy of the police complaint (FIR). For goods not received, attach proof of cancellation or communication with the merchant.""",
"""7. Declined card transactions
A card payment can be declined for several reasons. The most common are: insufficient balance in the linked account; international usage not enabled for an overseas or foreign-currency payment; the daily ATM or shopping limit has been reached; the card is blocked or expired; or an incorrect PIN was entered. Entering a wrong PIN three times in a row locks the card for 24 hours; it unlocks automatically, or immediately if you reset the PIN in the app. The decline reason is shown in the app under Cards > Transaction history. Aurora Bank staff and the assistant will never ask for your full card number, CVV, PIN or OTP.

8. Escalation
If you are not satisfied with the resolution, write to the Principal Nodal Officer through the Grievance section of the app. If a complaint is not resolved within 30 days, you may approach the Banking Ombudsman."""])

PRIVACY = ("Aurora Bank - Customer Privacy Policy (Version 5.0, effective 1 November 2026)", [
"""1. What we collect
Aurora Bank collects identity and contact details (name, date of birth, address, phone number, email), KYC documents (PAN, Aadhaar or passport), account and transaction data, device and app usage data, and the content of conversations with our support channels, including the AI assistant.

2. Why we use it
We use personal data to open and operate accounts, carry out transactions, meet KYC and anti-money-laundering obligations, prevent fraud, answer service requests, and improve our services. Marketing messages are sent only with your consent, which you can withdraw at any time in the app under Profile > Privacy > Communication preferences.

3. Who we share it with
We share data only where required: with credit information companies for credit reporting, with regulators and law-enforcement agencies when the law requires it, with card networks and payment systems to complete transactions, and with service providers bound by contract to protect it. Aurora Bank never sells customer data.""",
"""4. Retention
Account and transaction records are kept for 10 years after the account is closed or the transaction is completed, as required by law. KYC records are kept for 10 years after the relationship ends. Conversations with the AI assistant are stored only in masked form (card numbers, ID numbers, phone numbers and email addresses are removed) and are deleted after 180 days.

5. Your rights
You can ask for a copy of the personal data we hold about you, ask us to correct inaccurate data, and withdraw consent for optional processing such as marketing. Requests are made in the app under Profile > Privacy or at any branch. We respond to requests within 30 days. Data that we must keep by law cannot be deleted before the retention period ends.

6. Security
Data is encrypted in transit and at rest. Staff access is limited to what their role needs and is logged. If a personal data breach is likely to harm you, we will inform you and the authorities within 72 hours of becoming aware of it.

7. Contact
Questions about this policy can be sent to the Data Protection Officer through the Privacy section of the app."""])

DEMO_DOC = ("Aurora Bank - Safe Deposit Locker Policy (Version 1.0, effective 1 December 2026)", [
"""1. Availability
Safe deposit lockers are available at selected Aurora Bank branches to customers who hold a savings or current account with the bank. Lockers are allotted on a first-come, first-served basis; when none is free, the customer is placed on a waiting list and given a waiting-list number.

2. Annual rent (plus GST)
- Small locker: INR 2,000 per year
- Medium locker: INR 4,000 per year
- Large locker: INR 8,000 per year
- Extra-large locker: INR 12,000 per year
Rent is payable in advance every April. A term deposit equal to three years' rent plus break-open charges is required at the time of allotment.

3. Access
Lockers can be operated Monday to Friday from 10:00 to 16:00 and on Saturday from 10:00 to 13:00, except on bank holidays. Each visit is recorded and an SMS alert is sent to the hirer.""",
"""4. Nomination and joint hirers
Hirers may nominate up to two individuals. Lockers can be hired jointly by up to four people with operating instructions such as "either or survivor".

5. Bank's liability
The bank does not know or insure the contents of a locker. If contents are lost because of fire, theft, building collapse or fraud by an employee, the bank's liability is limited to 100 times the current annual rent of the locker.

6. Prohibited items
Lockers must not be used to store weapons, explosives, drugs, cash meant for illegal purposes, or any perishable or hazardous material.

7. Non-payment of rent
If rent remains unpaid for 3 years, the bank may break open the locker after giving notice, in the presence of two witnesses, and the contents are kept in sealed custody."""])


def write_pdf(path: Path, title: str, pages: list[str]) -> None:
    pdf = FPDF()
    pdf.set_auto_page_break(auto=False)
    for i, body in enumerate(pages, start=1):
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 12)
        pdf.multi_cell(0, 6, title)
        pdf.ln(2)
        pdf.set_font("Helvetica", "", 10)
        pdf.multi_cell(0, 5, body)
        pdf.set_y(-15)
        pdf.set_font("Helvetica", "I", 8)
        pdf.cell(0, 5, f"Aurora Bank (fictional) - page {i} of {len(pages)}", align="C")
    pdf.output(str(path))


def write_docx(path: Path, pages: list[tuple[str, str]]) -> None:
    doc = Document()
    doc.styles["Normal"].font.size = Pt(10.5)
    for i, (heading, body) in enumerate(pages):
        doc.add_heading(heading, level=1 if i == 0 else 2)
        for para in body.split("\n"):
            if para.strip():
                doc.add_paragraph(para.strip())
        if i < len(pages) - 1:
            doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    doc.save(str(path))


def write_txt(path: Path, title: str, pages: list[str]) -> None:
    parts = [f"{title}\n\n{pages[0]}"] + list(pages[1:])
    text = "".join((f"\n\n--- Page {i} ---\n\n" if i > 1 else "") + p for i, p in enumerate(parts, start=1))
    path.write_text(text + "\n", encoding="utf-8")


def main() -> None:
    OUT.mkdir(exist_ok=True)
    (OUT / "demo-upload").mkdir(exist_ok=True)
    write_pdf(OUT / "savings-account-terms.pdf", *SAVINGS)
    write_pdf(OUT / "fees-and-charges-schedule.pdf", *FEES)
    write_docx(OUT / "personal-loan-eligibility-policy.docx", LOAN_PAGES)
    write_txt(OUT / "card-dispute-procedure.txt", *DISPUTE)
    write_txt(OUT / "customer-privacy-policy.txt", *PRIVACY)
    write_txt(OUT / "demo-upload" / "safe-deposit-locker-policy.txt", *DEMO_DOC)
    for p in sorted(OUT.rglob("*.*")):
        print(f"{p.relative_to(OUT)}  {p.stat().st_size} bytes")


if __name__ == "__main__":
    main()
