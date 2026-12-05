# ClassUp school-finance terminology standard

Owner mandate, 2026-12-05. Every billing and accounting screen, report, PDF, email,
WhatsApp message and AI-assistant reply uses this language. The database and API keep
their existing names (`billing_invoices`, `amount_paid`, `/api/v1/billing/...`); only what
people read changes.

The rule: everyday users (principal, parents, teachers, front office) never have to
interpret accounting jargon. Correct accounting terms stay available on the screens that
are for bursars and accountants (chart of accounts, profit and loss, cash position), with a
plain-language explanation next to them.

## 1. Default vocabulary

| Avoid (generic / commercial) | ClassUp default | Notes |
|---|---|---|
| Customer | Parent / Guardian | "Parent" in short labels, "Parent or guardian" in forms and letters |
| Customer account | Family account | One per family (all their children at the school) |
| Customer ledger | Student fee account | One per learner |
| Customer statement | Parent account statement | Per family or per learner |
| Product / item | Fee | "Charge" for once-off items (uniform, trip) |
| Product category | Fee category | Tuition, aftercare, transport, … (school-configurable) |
| Fee item (current UI) | Fee | The thing a school charges |
| Sales invoice | School fee invoice (short: Invoice) | |
| Accounts receivable | Outstanding school fees | Accountant view may show "(accounts receivable)" in brackets |
| Debtor / debtors list | Outstanding accounts | "Parents with outstanding fees" in sentences |
| Ageing / aged debtors | Outstanding fees by age | Buckets: Not yet due, 1–30 days, 31–60, 61–90, Over 90 days overdue |
| Sales revenue / revenue | Fee income | |
| Payment collection | Fee collection | |
| Collection rate | Fee collection rate | Collected ÷ billed for the period |
| Collection agent | Finance administrator (or the school's own title) | |
| Subscription | Recurring school fees | |
| Dunning | Payment reminders / fee follow-up | |
| Write-off | Fee written off | Bursar screens only |
| Credit memo | Credit note | |
| Unapplied / unallocated cash | Payments not yet matched to an invoice | |
| Customer credit | Account in credit | Never show a minus sign to parents (already the statement rule) |
| Organisation / tenant | School | |
| Business unit | Campus | |
| Transaction | Financial transaction (bursar) / Payment (parent) | |
| Order | Enrolment / fee arrangement | |
| Customer portal | Parent portal | |

## 2. Status words

Invoices (database enum unchanged):

| Stored | Bursar sees | Parent sees |
|---|---|---|
| DRAFT | Draft (not sent) | never shown |
| SENT | Awaiting payment | Due {date} |
| PARTIALLY_PAID | Part-paid | Part-paid, {amount} still due |
| PAID | Paid in full | Paid, thank you |
| OVERDUE | Overdue | Overdue since {date} |
| CANCELLED | Cancelled | never shown (or "Cancelled" on the statement line) |

Teacher view of a learner (only if the school switches it on; off by default):
**Account up to date**, **Outstanding fees**, or **Refer to school administration**. No
amounts, invoices or payment history, ever.

## 3. Who sees what

| Persona | Sees | Never sees |
|---|---|---|
| Principal / headmaster | Fees billed, fees collected, outstanding and overdue school fees, fee collection rate, expected fee income, monthly fee collection summary | Ledger mechanics |
| Bursar / finance administrator | Everything: fees and fee categories, fee assignments, invoices, payments, matching payments to invoices, receipts, credit notes, refunds, statements, outstanding fee reports, reminders, payment arrangements, reconciliation, plus the accounting screens | — |
| Teacher | Academic work only. Optionally the three-word status above | Amounts, invoices, payments |
| Parent / guardian | School fees, fees due, outstanding balance, next payment due, payment history, download invoice, download receipt, account statement, how to pay, payment arrangements | General ledger, journals, allocations, "accounts receivable", other families |
| Learner | Nothing financial by default | Family finances |

## 4. School-configurable labels

Schools can rename these in Settings. Stored in `tenant.settings.terminology` (the existing
mechanism, extended), with the defaults below. One data model and one API for every school.

| Key | Default | Common alternatives |
|---|---|---|
| student / students | Learner / Learners (schools), Child / Children (daycare) | Student, Pupil |
| parent / parents | Parent / Parents | Guardian, Family |
| teacher / teachers | Teacher / Teachers | Educator |
| class / classes | Class / Classes | Grade, Year group, Room |
| principal | Principal | Headmaster, Headmistress, Head of school, Centre manager |
| bursar | Bursar | Finance administrator, Finance office, Accounts office |
| school_fees | School fees | Tuition fees, Daycare fees |
| campus / campuses | Campus / Campuses | Branch, Site |
| term / terms | Term / Terms | Semester, Quarter |

## 5. Default fee categories

Seeded for a new school, and each school can rename, hide or add its own: Tuition fees,
Registration fees, Enrolment fees, Daycare fees, Aftercare fees, Transport fees, Meal fees,
Extracurricular fees, Activity fees, Uniform, Stationery, Development levy, Other.

Adjustments (applied to a fee, never a separate charge): Sibling discount, Staff discount,
Early-payment discount, Bursary, Scholarship, Fee exemption.

## 6. Message tone and default templates

Every message reads as if it came from the school office: courteous, clear, never threatening.
Schools can edit every template. Variables: `{{guardian_name}}`, `{{student_name}}`,
`{{school_name}}`, `{{invoice_number}}`, `{{invoice_amount}}`, `{{outstanding_amount}}`,
`{{due_date}}`, `{{billing_period}}`, `{{payment_link}}`, `{{school_phone}}`,
`{{school_email}}`.

**Invoice issued**
> Dear {{guardian_name}},
>
> Please find attached the school fee invoice for {{student_name}} for {{billing_period}}.
> The amount payable is {{invoice_amount}}, with payment due on {{due_date}}.
>
> You can view your invoice and how to pay using the link below.
>
> Thank you.
> {{school_name}} Administration

**Friendly reminder (before or on the due date)**
> Dear {{guardian_name}},
>
> This is a friendly reminder that the school fees for {{student_name}} are due on
> {{due_date}}. The outstanding amount is {{outstanding_amount}}.
>
> If you have already made payment, kindly disregard this reminder. Thank you for your
> continued support.
> {{school_name}} Administration

**Overdue reminder**
> Dear {{guardian_name}},
>
> Our records indicate that the school fees for {{student_name}} remain outstanding. The
> current outstanding balance is {{outstanding_amount}}.
>
> We kindly request that you arrange payment or contact the school office should you need
> assistance with a payment arrangement.
>
> Thank you for your attention.
> {{school_name}} Administration

WhatsApp messages use the Meta-approved templates. Wording changes there need Meta
re-approval, so schools edit the email and in-app text, and WhatsApp keeps the approved copy
with the school's values filled in.

## 7. Review checklist (before any finance screen or message ships)

1. Principal: can I see how the school is doing without accounting knowledge?
2. Bursar: can I finish the task without leaving the page or guessing?
3. Teacher: do I see only what my role needs (nothing, or the three-word status)?
4. Parent: do I know what was charged, what I paid, what's left, when it's due, how to pay,
   and where my proof of payment is?
5. Learner: is family finance kept out of my view?

Every finance screen answers a real school question, for example "Which parents haven't paid?",
"What's due this week?" or "How much did we collect this month?", and its heading says so.
