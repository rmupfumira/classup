"""Structured help content for the in-app user guide.

Edit this file to update the help articles. Each topic has:
- slug: URL-safe identifier (used in /help/{slug})
- title: page heading
- short: one-line description shown on the index card
- icon: heroicon name (matching the SVG in templates/help/topic.html)
- roles: which roles see this article — any of: school_admin, super_admin
- category: section grouping on the help index
- overview: intro paragraph shown at the top of the article
- steps: list of {title, body, tip?} dicts — numbered step-by-step
- examples: list of {title, body} dicts — worked examples
- related: list of slugs to show as 'Related topics'
"""

from typing import Any


HELP_TOPICS: dict[str, dict[str, Any]] = {
    # ==================== GETTING STARTED ====================
    "getting-started": {
        "title": "Getting Started",
        "short": "First steps after logging in — the onboarding wizard, school info, and adding your first class.",
        "icon": "sparkles",
        "roles": ["school_admin"],
        "category": "Basics",
        "overview": (
            "When you first log in, ClassUp guides you through a 5-step onboarding wizard. "
            "Once onboarding is complete, your school is ready to use all the features your plan includes."
        ),
        "steps": [
            {
                "title": "Complete the onboarding wizard",
                "body": (
                    "After your first login, you'll see the onboarding wizard automatically. "
                    "Fill in your school name, upload a logo, choose a timezone, and pick a primary colour. "
                    "Click Next through each step. You can't skip steps, but you can come back later from Settings."
                ),
                "tip": "Use a PNG or JPG logo under 1MB. The primary colour is used across emails and the login page.",
            },
            {
                "title": "Pick your education type",
                "body": (
                    "On step 2, choose Daycare, Primary School, High School, K-12, or Combined. "
                    "This automatically turns on the right feature toggles and adjusts terminology (e.g. \"child\" vs. \"student\")."
                ),
                "tip": None,
            },
            {
                "title": "Create at least one class",
                "body": (
                    "Step 3 requires you to add at least one class. Enter a name (e.g. \"Grade 1A\" or \"Butterfly Room\"), "
                    "pick a grade level, and set a capacity if you want. You can add more classes later from the Classes tab."
                ),
                "tip": None,
            },
            {
                "title": "Invite teachers (optional)",
                "body": (
                    "Step 4 lets you invite teachers by email. They'll get a link to set their own password. "
                    "You can skip this and do it later from the Teachers tab."
                ),
                "tip": None,
            },
            {
                "title": "Finish the wizard",
                "body": (
                    "Review your setup on step 5 and click Finish. You'll be taken to your dashboard, and the wizard won't appear again."
                ),
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["students", "classes", "teachers"],
    },
    # ==================== STUDENTS ====================
    "students": {
        "title": "Managing Students",
        "short": "Add, edit, search, and export your student list. Link parents via invitation.",
        "icon": "users",
        "roles": ["school_admin"],
        "category": "People",
        "overview": (
            "The Students tab is where you manage every child enrolled at your school. "
            "You can add them one at a time, import many from a spreadsheet, search and filter, and export to CSV or PDF."
        ),
        "steps": [
            {
                "title": "Add a single student",
                "body": (
                    "Go to Students → click the purple + Add Student button. Fill in at least First Name, "
                    "Last Name, and Class. Date of birth, medical info, allergies, and emergency contacts are optional but recommended. Click Save."
                ),
                "tip": "Medical info and allergies are highly visible on the student detail page — use them for anything a teacher needs to know immediately.",
            },
            {
                "title": "Import many students at once",
                "body": (
                    "Go to Imports → Students. Download the CSV template if you need one, fill it in with your students' details, then upload it. "
                    "You'll see a preview screen to map your columns. Confirm and the import runs in the background."
                ),
                "tip": "The only required columns are first_name and last_name. Everything else is optional.",
            },
            {
                "title": "Search and filter",
                "body": (
                    "On the Students page, use the search box to filter by name. Use the dropdowns to filter by Class or Grade Level. "
                    "Leave them blank to see everyone."
                ),
                "tip": None,
            },
            {
                "title": "Export the list",
                "body": (
                    "Use the CSV or PDF buttons at the top of the Students page to download your current filtered list. "
                    "The Print button opens the browser print dialog with a cleaned-up layout."
                ),
                "tip": "Filter first, then export — the exported file matches what you see on screen.",
            },
            {
                "title": "Invite a parent",
                "body": (
                    "Click a student to open their detail page, then click Invite Parent. Enter the parent's name and email. "
                    "They'll get a link to set their own password. Once they sign up, they're automatically linked to this student."
                ),
                "tip": "Parents only see their own children — they can never see other families' data.",
            },
        ],
        "examples": [
            {
                "title": "Example: mid-term transfer",
                "body": (
                    "A new learner joins in Term 2. Go to Students → + Add Student → fill in their name and assign them to Grade 3B. "
                    "Then open their detail and click Invite Parent to send login instructions to the parent's email."
                ),
            }
        ],
        "related": ["classes", "attendance", "parents"],
    },
    # ==================== CLASSES ====================
    "classes": {
        "title": "Classes & Teachers",
        "short": "Create classes, assign teachers, and manage class rosters.",
        "icon": "academic-cap",
        "roles": ["school_admin"],
        "category": "People",
        "overview": (
            "A class is a group of students taught together. Each class can have a primary teacher and any number of additional teachers. "
            "Students belong to exactly one class."
        ),
        "steps": [
            {
                "title": "Create a class",
                "body": (
                    "Go to Classes → + Add Class. Enter a name (e.g. \"Grade 7A\"), pick a grade level, and set capacity if you want to limit enrolment. Save."
                ),
                "tip": None,
            },
            {
                "title": "Assign teachers",
                "body": (
                    "Open a class → Teachers tab → Add Teacher. Pick from the dropdown. Mark one as Primary so the system knows which teacher is the default for auto-generated timetables and reports."
                ),
                "tip": "A teacher can be assigned to as many classes as you want. They'll see a class-picker in the navbar to switch between them.",
            },
            {
                "title": "Move students between classes",
                "body": (
                    "Edit the student → change their Class dropdown → Save. Attendance history, reports, and messages stay intact."
                ),
                "tip": None,
            },
            {
                "title": "Delete a class safely",
                "body": (
                    "Open the class → Edit → Delete. Any students in the class are automatically unassigned (not deleted), so you can reassign them to another class afterwards."
                ),
                "tip": "The class is soft-deleted — attendance and report history is preserved.",
            },
        ],
        "examples": [],
        "related": ["students", "teachers", "timetable"],
    },
    # ==================== ATTENDANCE ====================
    "attendance": {
        "title": "Attendance",
        "short": "Mark daily attendance, view history, and get stats. Parents are automatically notified of absences.",
        "icon": "check-badge",
        "roles": ["school_admin"],
        "category": "Daily Operations",
        "overview": (
            "Teachers mark attendance every day with a simple toggle interface. Parents are automatically notified "
            "of absences or late arrivals by email and in-app notification."
        ),
        "steps": [
            {
                "title": "Mark attendance for a class",
                "body": (
                    "Go to Attendance. Pick the class (teachers only see their own classes) and the date — today by default. "
                    "You'll see every student in the class. Tap each one to cycle through PRESENT → LATE → ABSENT → EXCUSED. "
                    "The time is auto-recorded when you mark PRESENT."
                ),
                "tip": "Use 'Mark all Present' to save time — then just change the exceptions.",
            },
            {
                "title": "Add a note",
                "body": (
                    "Tap the note icon next to a student's row to add context (e.g. \"arrived at 9:15 — traffic\"). Notes are visible to the school admin on the attendance history."
                ),
                "tip": None,
            },
            {
                "title": "View history",
                "body": (
                    "Click a student to open their detail page → Attendance tab. You'll see a calendar view of every day with the status and any notes."
                ),
                "tip": None,
            },
            {
                "title": "Check class stats",
                "body": (
                    "School admins can go to Attendance → Stats to see attendance rates per class, flag chronic absenteeism, and identify trends."
                ),
                "tip": None,
            },
        ],
        "examples": [
            {
                "title": "Example: a sick child",
                "body": (
                    "Sipho is absent on Monday. Teacher marks him ABSENT. The system sends his parents an email and an in-app notification: \"Sipho Dlamini was marked absent today.\" Parents can reply to the message to explain."
                ),
            }
        ],
        "related": ["messaging", "reports"],
    },
    # ==================== REPORTS ====================
    "reports": {
        "title": "Reports & Templates",
        "short": "Daily reports (daycare), report cards (school), and customisable templates.",
        "icon": "document-text",
        "roles": ["school_admin"],
        "category": "Daily Operations",
        "overview": (
            "Reports are built from templates. Daycare tenants get a daily activity template; primary/high schools "
            "get a report card template with subjects and grading. Admins can customise every template."
        ),
        "steps": [
            {
                "title": "Create a report for a student",
                "body": (
                    "From a student's detail page, click Create Report. Pick the template that matches (daily activity or report card). "
                    "Fill in each section. You can save as a Draft to come back to it."
                ),
                "tip": "Drafts are private to staff — parents don't see them until you finalise.",
            },
            {
                "title": "Finalise the report",
                "body": (
                    "Open a draft → click Finalise. Parents are notified by email and in-app. The report becomes read-only (you can still edit by re-opening the draft)."
                ),
                "tip": None,
            },
            {
                "title": "Customise a template",
                "body": (
                    "Go to Reports → Templates → Edit. Add or remove sections, change field types (checklist, narrative, academic grades), "
                    "or create a whole new template. Each template can be scoped to specific grade levels."
                ),
                "tip": "Start from the default template and tweak — don't build from scratch unless you need to.",
            },
            {
                "title": "Academic grades section",
                "body": (
                    "For report cards, add an Academic Grades section. Pick your grading system (e.g. 0-100% with A/B/C/D/E grades). "
                    "The system pulls the class's subjects automatically — just enter each student's marks."
                ),
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["academic", "students"],
    },
    # ==================== MESSAGING ====================
    "messaging": {
        "title": "Messaging & Announcements",
        "short": "Send school-wide or class announcements. Parents can reply. Share photos and documents too.",
        "icon": "chat-bubble",
        "roles": ["school_admin"],
        "category": "Communication",
        "overview": (
            "ClassUp has a full messaging system: school-wide announcements, class announcements, individual student messages, "
            "and two-way replies with parents."
        ),
        "steps": [
            {
                "title": "Send a school-wide announcement",
                "body": (
                    "Go to Messages → Compose → choose Announcement. Type your subject and body. Hit Send. "
                    "Every parent and staff member receives it in-app and by email."
                ),
                "tip": "Use this sparingly — for sports day, public holidays, emergencies. Everyday stuff belongs in class announcements.",
            },
            {
                "title": "Send a class announcement",
                "body": (
                    "Compose → Class Announcement → pick the class. Only parents of that class will receive it."
                ),
                "tip": None,
            },
            {
                "title": "Message one student's parents",
                "body": (
                    "Compose → Student Message → pick the student. Only their linked parents see it."
                ),
                "tip": None,
            },
            {
                "title": "Share photos or documents",
                "body": (
                    "Compose → Class Photo (or School Document). Drag and drop the files. Add a caption. Send. "
                    "Parents see them in their inbox and in the Photos/Documents gallery."
                ),
                "tip": "Photos are compressed automatically. Documents up to 10MB are supported.",
            },
            {
                "title": "Reply to a parent",
                "body": (
                    "Open a message in your inbox. Type a reply in the text box at the bottom and send. The parent gets notified."
                ),
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["photos", "attendance"],
    },
    # ==================== PHOTOS ====================
    "photos": {
        "title": "Photos & Documents",
        "short": "Upload photos and documents to share with parents.",
        "icon": "photo",
        "roles": ["school_admin"],
        "category": "Communication",
        "overview": (
            "Separate galleries for photos and documents. Admin can share school-wide; teachers can share with their own class."
        ),
        "steps": [
            {
                "title": "Upload a photo",
                "body": (
                    "Go to Photos → + Upload. Drag and drop (or click to browse). "
                    "Photos are compressed and resized automatically; each one is under 1MB after processing."
                ),
                "tip": "Supported formats: JPG, PNG, WebP, HEIC. Max 5MB before compression.",
            },
            {
                "title": "Upload a document",
                "body": (
                    "Go to Documents → + Upload. Supported: PDF, Word. Max 10MB."
                ),
                "tip": None,
            },
            {
                "title": "Share a file via a message",
                "body": (
                    "From Messages → Compose → pick Photo or Document type → attach your file. Parents get a link they can download."
                ),
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["messaging"],
    },
    # ==================== BILLING ====================
    "billing": {
        "title": "Billing",
        "short": "Fee items, invoices, payments, arrears reporting, and parent statements.",
        "icon": "currency",
        "roles": ["school_admin"],
        "category": "Finance",
        "overview": (
            "Billing lets you charge parents for school fees. Create reusable fee items (monthly, termly, or annual), "
            "generate invoices in bulk, record payments, and see who's in arrears."
        ),
        "steps": [
            {
                "title": "Set up fee items",
                "body": (
                    "Go to Billing → Fee Items → + New. Enter a name (e.g. \"Monthly Tuition — Grade 5\"), amount, and frequency. "
                    "Choose whether it applies to all students or just a specific class."
                ),
                "tip": "Set up all your fee items first, before you start invoicing.",
            },
            {
                "title": "Generate invoices in bulk",
                "body": (
                    "Go to Billing → Invoices → Generate Invoices. Pick the fee items you want to include and the billing period. "
                    "The system creates one invoice per eligible student, numbered INV-YYYY-NNNN."
                ),
                "tip": None,
            },
            {
                "title": "Send an invoice to parents",
                "body": (
                    "Open a DRAFT invoice → click Send. Parents receive an email with a PDF attached, and the invoice moves to SENT status."
                ),
                "tip": None,
            },
            {
                "title": "Record a payment",
                "body": (
                    "Open the invoice → Record Payment → enter the amount, method (Cash, EFT, Card, etc), and date. "
                    "The balance updates automatically. Once fully paid, status changes to PAID."
                ),
                "tip": "Partial payments are supported — status becomes PARTIALLY_PAID.",
            },
            {
                "title": "Check arrears",
                "body": (
                    "Go to Billing → Arrears Report. You'll see each student's Total Due, Paid, Outstanding, and ageing breakdown "
                    "(Current, 30 days, 60 days, 90+ days). Filter by class or export to CSV."
                ),
                "tip": "Set up recurring overdue reminders in Settings → Billing to automate this.",
            },
        ],
        "examples": [
            {
                "title": "Example: monthly tuition",
                "body": (
                    "Create a fee item called \"Monthly Tuition\" at R3,500, frequency MONTHLY, applies to ALL. "
                    "On the 1st of each month, go to Invoices → Generate → tick Monthly Tuition → billing period 1st–30th. "
                    "Hit Generate. Every active student gets a R3,500 invoice. Send them all with one click."
                ),
            }
        ],
        "related": ["students", "accounting"],
    },
    # ==================== ACCOUNTING ====================
    "accounting": {
        "title": "Accounting",
        "short": "A simple in-house bookkeeping module — record income, expenses, transfers, and run P&L reports.",
        "icon": "currency",
        "roles": ["school_admin"],
        "category": "Finance",
        "overview": (
            "Accounting lets your school do basic bookkeeping without a separate package like Sage or QuickBooks. "
            "Track every cent in and out, manage multiple bank accounts, see your monthly profit and loss, and "
            "watch your cash position in real time.\n\n"
            "ClassUp uses cash-basis accounting: transactions are recorded when money actually moves, not when "
            "an invoice is created. Sending an invoice in Billing does NOT post anything to your books — only "
            "when a parent PAYS that invoice does the system automatically create an Income entry against the "
            "Tuition Fees account on your default bank. This matches how most small/medium schools track money "
            "and keeps the books simple. If you need accrual accounting (recognising revenue when invoiced "
            "rather than when paid), you'll want a dedicated package like Sage — ClassUp won't do that."
        ),
        "steps": [
            {
                "title": "Open the Accounting module",
                "body": (
                    "Click Accounting in the sidebar. The Dashboard shows this-month's income, expenses, "
                    "net profit, and total cash across all bank accounts. The sub-navigation bar lets you "
                    "jump to Expenses, Income, Vendors, Banks, Chart of Accounts, or Reports."
                ),
                "tip": "Accounting only appears in the sidebar if your plan includes it. If it's missing, contact your administrator.",
            },
            {
                "title": "Set up your bank accounts",
                "body": (
                    "Go to Accounting → Banks → + Add bank. Enter the bank name (e.g. FNB, Standard Bank), "
                    "your account number, branch code, and current opening balance. Tick Default for the account "
                    "you use most — it'll be pre-selected on every transaction form. The Operating Account is "
                    "created automatically when your school is set up."
                ),
                "tip": "Opening balance should be the balance on the day you start using ClassUp. All future income/expenses build from there.",
            },
            {
                "title": "Understand your chart of accounts",
                "body": (
                    "The Chart of Accounts is the filing cabinet for every penny in and out of your school — "
                    "every transaction gets dropped into one of these labelled folders, so when you run reports later "
                    "you can see exactly where the money came from and where it went. Open Accounting → Chart of Accounts "
                    "and you'll see five sections:\n\n"
                    "• Income (4xxx) — money coming in: Tuition Fees, Donations, Government Grants, Fundraising.\n"
                    "• Expense (5xxx) — money going out: Salaries, Rent, Utilities, Stationery, Maintenance.\n"
                    "• Asset (1xxx) — things the school owns: Cash on Hand.\n"
                    "• Liability (2xxx) — things the school owes: Loans Payable, Accrued Expenses.\n"
                    "• Equity (3xxx) — ownership / net worth. For-profit schools use Owner's Capital and "
                    "Retained Earnings; non-profits use Net Assets (Unrestricted and Restricted). Pick the "
                    "ones that match your structure and deactivate the rest.\n\n"
                    "The codes (4000, 5010, etc.) are standard accounting conventions — the numbers don't matter "
                    "functionally; they just keep things organised and please your accountant. ClassUp seeds these "
                    "defaults the first time you open Accounting, so you can start recording right away."
                ),
                "tip": "Use account codes that match your existing bookkeeping if you've got an accountant — they'll thank you.",
            },
            {
                "title": "Customise the chart for your school",
                "body": (
                    "The defaults cover most schools, but every school is different. On the Chart of Accounts page:\n\n"
                    "• Click + Add account to create your own category (e.g. \"School Trip Fees\" under Income, or "
                    "\"Music Equipment\" under Expense).\n"
                    "• Click Edit on any account to rename it or change its description.\n"
                    "• Click Deactivate on accounts you don't use — they'll stop appearing in the dropdowns when "
                    "recording transactions, but historical data stays intact.\n\n"
                    "One special account: Tuition Fees (code 4000) is marked System and protected from delete/deactivate. "
                    "That's because every payment recorded in Billing automatically files itself under this account, "
                    "and removing it would break that link. You can still rename it if you call tuition something different."
                ),
                "tip": "You don't need to be an accountant. If you're not sure where a transaction belongs, \"Other Income\" and \"Other Expenses\" are catch-all categories you can always use.",
            },
            {
                "title": "Record an expense",
                "body": (
                    "Click Accounting → Expenses → + Record expense. Enter the date, amount, category (e.g. Stationery), "
                    "the bank account it was paid from, an optional vendor, and a description. Save. The transaction "
                    "appears in the table immediately, and your bank balance drops by that amount on the dashboard."
                ),
                "tip": "Add vendors first (Accounting → Vendors) if you want a dropdown of suppliers to pick from.",
            },
            {
                "title": "Record income (non-tuition)",
                "body": (
                    "Use Accounting → Income → + Record income for grants, donations, fundraising proceeds, or "
                    "anything that isn't an invoiced fee. Tuition payments captured in Billing show up here "
                    "automatically with a blue Billing badge — you can't delete those (they'll re-link if you do)."
                ),
                "tip": None,
            },
            {
                "title": "Run reports",
                "body": (
                    "Go to Accounting → Reports. Pick a date range (or click This month / This quarter / YTD), "
                    "then Run reports. You get three at once: Profit & Loss (income vs expenses with totals + net), "
                    "Expenses by Category (with percentage share), and Cash Position (live balances across all banks). "
                    "Click Print for a paper copy or PDF (use \"Save as PDF\" from the print dialog)."
                ),
                "tip": "Print reports monthly and email them to your accountant or board members.",
            },
        ],
        "examples": [
            {
                "title": "Example: paying the electricity bill",
                "body": (
                    "Eskom invoices you R8,200 on 15 May. Go to Expenses → + Record expense. "
                    "Date: 2026-05-15, Amount: 8200, Category: Utilities, Bank: Operating Account, "
                    "Vendor: (add Eskom if not yet there), Description: \"May 2026 electricity\". Save. "
                    "On the dashboard, May expenses jump by R8,200 and Operating Account drops by R8,200."
                ),
            },
            {
                "title": "Example: a parent pays tuition via EFT",
                "body": (
                    "1. You generate a monthly tuition invoice for R3,500 in Billing → nothing posts to "
                    "Accounting yet (cash-basis: invoicing alone isn't a money movement).\n"
                    "2. Parent EFTs R3,500. You open the invoice → Record Payment → enter R3,500, method "
                    "EFT, today's date → save.\n"
                    "3. Now Accounting kicks in automatically. ClassUp creates an INCOME transaction against "
                    "the Tuition Fees account on your default bank, marked auto-linked.\n"
                    "4. Your bank balance and P&L update immediately — no double-capture needed. If you ever "
                    "delete the payment in Billing, the matching Accounting entry goes with it."
                ),
            },
            {
                "title": "Example: monthly board report",
                "body": (
                    "First of every month, go to Reports → click This month → Run reports → Print. "
                    "You get a one-page summary: total income (broken down by source), total expenses "
                    "(broken down by category with percentages), net profit, and current cash position. "
                    "Email it to your board or save as PDF for the records."
                ),
            },
        ],
        "related": ["billing", "students"],
    },
    # ==================== TIMETABLE ====================
    "timetable": {
        "title": "Timetable",
        "short": "Set up a school day, auto-generate class timetables, and view per-teacher schedules.",
        "icon": "calendar",
        "roles": ["school_admin"],
        "category": "Daily Operations",
        "overview": (
            "The timetable module (primary/high school only) lets you configure your school day (days + periods + breaks), "
            "then auto-generate a weekly timetable for each class. Teachers see their own schedule; parents see their child's."
        ),
        "steps": [
            {
                "title": "Configure the school day",
                "body": (
                    "Go to Timetable → Day Config. Set the days of the week, then add period rows. "
                    "Each row has an index, a label (e.g. \"Period 1\" or \"Break\"), a start and end time, and a break checkbox. Save."
                ),
                "tip": "Breaks won't get lessons assigned — they're shown as empty grey cells in the grid.",
            },
            {
                "title": "Create a timetable for a class",
                "body": (
                    "Go to Timetable → + New Timetable → pick a class that has subjects assigned → give it a name like \"Grade 7A - Term 1\". "
                    "You'll land on an empty grid."
                ),
                "tip": "The class must have subjects assigned first — go to Class → Subjects if not.",
            },
            {
                "title": "Auto-generate the draft",
                "body": (
                    "On the timetable grid, click Auto-Generate Draft. You can leave the weekly-hours blank for even distribution, "
                    "or enter a specific count for each subject (e.g. Maths: 8 periods/week). Hit Generate. "
                    "The grid fills with subject + teacher cells, spread across days."
                ),
                "tip": "The generator picks the class's primary teacher by default, and avoids double-booking teachers across classes.",
            },
            {
                "title": "Edit a cell manually",
                "body": (
                    "Click any cell in the grid. A popup lets you change the subject or teacher, or clear the cell. AJAX save — no reload."
                ),
                "tip": "Conflict badges appear on cells where the teacher is double-booked elsewhere.",
            },
            {
                "title": "Teacher's view",
                "body": (
                    "Teachers log in and go to Timetable → they see their own schedule across all classes, read-only."
                ),
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["academic", "classes"],
    },
    # ==================== ACADEMIC ====================
    "academic": {
        "title": "Subjects & Grading",
        "short": "Set up subjects, assign them to classes, and configure grading scales.",
        "icon": "book-open",
        "roles": ["school_admin"],
        "category": "School Setup",
        "overview": (
            "For primary and high schools, you'll set up subjects (e.g. Maths, English), assign them to classes, "
            "and configure grading systems (e.g. 80-100 = A)."
        ),
        "steps": [
            {
                "title": "Quick setup with defaults",
                "body": (
                    "Go to Settings → Academic → Setup Defaults. Pick Primary (9 subjects) or High School (10 subjects). "
                    "The system creates a complete set of common subjects and a default grading system in one click."
                ),
                "tip": None,
            },
            {
                "title": "Add a subject manually",
                "body": (
                    "Settings → Academic → Subjects → + New. Enter name (e.g. Geography), code (must be unique), default total marks (usually 100)."
                ),
                "tip": None,
            },
            {
                "title": "Assign subjects to a class",
                "body": (
                    "Open a class → Subjects tab → Add. Pick subjects and set per-class totals if they differ from the default. "
                    "Mark as compulsory if required."
                ),
                "tip": "Use Bulk Assign to copy subjects from another class if they have the same curriculum.",
            },
            {
                "title": "Configure grading",
                "body": (
                    "Settings → Academic → Grading Systems. Create or edit bands (e.g. 80-100 A, 70-79 B, etc). "
                    "Mark one as default — it's used on report cards unless overridden."
                ),
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["reports", "timetable"],
    },
    # ==================== TEACHERS ====================
    "teachers": {
        "title": "Inviting Teachers",
        "short": "Invite teachers by email so they can access the classes they teach.",
        "icon": "user-plus",
        "roles": ["school_admin"],
        "category": "People",
        "overview": "Teachers are invited by email. Once they sign up, assign them to their classes.",
        "steps": [
            {
                "title": "Send an invitation",
                "body": "Go to Teachers → Invite Teacher → enter name + email → Send. The teacher gets an email with a link to set their own password.",
                "tip": None,
            },
            {
                "title": "Resend or cancel",
                "body": "Pending invitations are listed on the Teachers page. Use the Resend button if they didn't get the email, or Cancel to revoke.",
                "tip": None,
            },
            {
                "title": "Assign to classes",
                "body": "Once the teacher has signed up, go to Classes → pick a class → Teachers tab → Add Teacher.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["classes"],
    },
    # ==================== PARENTS ====================
    "parents": {
        "title": "Inviting Parents",
        "short": "Invite parents to sign up and link them to their child.",
        "icon": "user-group",
        "roles": ["school_admin"],
        "category": "People",
        "overview": (
            "Parents are invited from a specific student's detail page. They register with their own password and are automatically "
            "linked to that student. They can only ever see their own children's data."
        ),
        "steps": [
            {
                "title": "Send an invitation",
                "body": "Open a student → Invite Parent → fill in name + email → Send. The email contains a secure one-time link.",
                "tip": "You can invite multiple parents per student (e.g. mom and dad). Just repeat for each.",
            },
            {
                "title": "Parent registration",
                "body": "The parent clicks the link → their name and email are pre-filled (read-only) → they set a password → submit. They're auto-logged-in and linked to their child.",
                "tip": None,
            },
            {
                "title": "Link to additional children",
                "body": "If a family has more than one child, invite the parent from each child's page using the same email. The system links them all.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["students", "messaging"],
    },
    # ==================== SUBSCRIPTION ====================
    "subscription": {
        "title": "Your Subscription",
        "short": "View your plan, change plans, and understand which features your plan unlocks.",
        "icon": "credit-card",
        "roles": ["school_admin"],
        "category": "Account",
        "overview": (
            "ClassUp is a subscription service. Each plan unlocks a specific set of features — "
            "billing, photo sharing, document sharing, timetable, subjects & grading, and WhatsApp "
            "notifications. Switching plans changes which features you can access immediately. "
            "New schools start on a free trial; pick a plan before the trial ends or your access "
            "will be paused until you do."
        ),
        "steps": [
            {
                "title": "Check your trial",
                "body": "The dashboard shows a banner with days remaining on your trial. Click View Plans on the banner to see your options.",
                "tip": None,
            },
            {
                "title": "Pick a plan",
                "body": (
                    "Go to Subscription → browse the available plans → click Select on the one you want. "
                    "If you're on a trial, you switch immediately without being charged; you'll be charged when the trial ends. "
                    "The features included in each plan are listed on the plan card — pick the one that has everything you need."
                ),
                "tip": "If you need just one more feature (e.g. billing), switch to a plan that includes it rather than asking support to 'turn it on' — plans are the source of truth.",
            },
            {
                "title": "What happens when you switch plans",
                "body": (
                    "As soon as you activate a new plan, its features take effect. Features the new plan includes are enabled automatically, "
                    "and features it doesn't include are hidden from your sidebar and blocked on the API. Existing data (invoices, photos, etc.) "
                    "is preserved — you just can't create new entries for disabled features until you switch back to a plan that includes them."
                ),
                "tip": None,
            },
            {
                "title": "Pay via Paystack",
                "body": (
                    "When you're ready to pay, click Initialize Payment on the Subscription page. You'll be sent to Paystack's secure checkout "
                    "(card or EFT). Once paid, your account activates immediately."
                ),
                "tip": None,
            },
            {
                "title": "Why did a feature disappear?",
                "body": (
                    "If a menu item has vanished from your sidebar or a page shows the yellow 'not included in your current plan' banner, "
                    "your current plan doesn't include that feature. Go to Subscription and switch to a plan that does."
                ),
                "tip": None,
            },
        ],
        "examples": [
            {
                "title": "Example: needing the timetable module",
                "body": (
                    "Your school is on the Essentials plan but you realise you need to publish weekly timetables. "
                    "Go to /subscription → see which plans include Timetable → select Professional. Timetable appears "
                    "in the sidebar immediately, and teachers + parents can now see their schedules."
                ),
            }
        ],
        "related": ["locked-features", "settings"],
    },
    # ==================== EFT PAYMENT (school admin) ====================
    "eft-payment": {
        "title": "Pay by EFT",
        "short": "An alternative to Paystack — pay by bank transfer and upload proof of payment.",
        "icon": "credit-card",
        "roles": ["school_admin"],
        "category": "Account",
        "overview": (
            "If you prefer not to use Paystack (card or their inline EFT), you can pay your subscription "
            "by direct bank transfer. Upload your proof of payment and super admin will review and "
            "activate your subscription, usually within 1 business day."
        ),
        "steps": [
            {
                "title": "Go to the EFT payment page",
                "body": "From /subscription, click 'Pay by EFT →' on the right of the two payment options.",
                "tip": None,
            },
            {
                "title": "Get the banking details",
                "body": (
                    "The page shows ClassUp's bank name, account holder, account number, branch code, and any "
                    "reference instructions. Click 'Copy details' to grab them all at once. Make the payment from your bank, "
                    "using the reference format you've been asked to use (typically your school name and the month/period)."
                ),
                "tip": "Use your school name in the reference so we can identify the payment quickly.",
            },
            {
                "title": "Upload the proof of payment",
                "body": (
                    "Back on the EFT page, fill in the amount you paid, the reference you used, and upload the PDF "
                    "or screenshot of the bank transfer. Add optional notes if there's anything we should know. Submit."
                ),
                "tip": "PDF or image (JPG/PNG). Max 10MB.",
            },
            {
                "title": "Wait for approval",
                "body": (
                    "Super admin will review and either approve (your subscription activates immediately) or reject "
                    "with a reason (e.g. wrong amount). You'll get an in-app notification either way. "
                    "Your submission status (PENDING / APPROVED / REJECTED) is visible in the 'Your EFT submissions' table on the same page."
                ),
                "tip": None,
            },
            {
                "title": "Resubmit if rejected",
                "body": (
                    "If your payment was rejected, the reason is shown on your submissions table. "
                    "Fix the issue (re-do the transfer, use the right reference, etc.) and upload a new proof of payment."
                ),
                "tip": None,
            },
        ],
        "examples": [
            {
                "title": "Example: monthly subscription by EFT",
                "body": (
                    "Your school is on the Professional plan at R999/mo. On the 1st of the month you do an EFT of "
                    "R999 to ClassUp's account using reference 'SUNSHINE-APR26'. You then go to /subscription/eft, "
                    "enter R999, the reference, and upload the payment confirmation PDF. Within a business day you "
                    "get a notification: 'Payment approved — subscription active.' Your account is paid up for another 30 days."
                ),
            }
        ],
        "related": ["subscription", "locked-features"],
    },
    # ==================== LOCKED FEATURES (both roles) ====================
    "locked-features": {
        "title": "Locked Features & Plans",
        "short": "Why some menu items are missing, and how plan gating works in ClassUp.",
        "icon": "credit-card",
        "roles": ["school_admin", "super_admin"],
        "category": "Account",
        "overview": (
            "ClassUp controls access to premium features at the plan level. When you're subscribed to a "
            "plan, only that plan's features are available to your staff and parents. If you try to use a "
            "feature not in your plan, you'll be redirected to the Subscription page with a helpful banner."
        ),
        "steps": [
            {
                "title": "Core features are always available",
                "body": (
                    "No plan ever takes away the basics: attendance, messaging, announcements, reports, students, classes, "
                    "teachers, invitations, settings, profile, and the help centre. These work regardless of subscription status."
                ),
                "tip": None,
            },
            {
                "title": "Premium features are plan-controlled",
                "body": (
                    "Billing, Photo Sharing, Document Sharing, Timetable, Subjects & Grading, and WhatsApp are each unlocked by specific plans. "
                    "A super admin configures which features each plan includes; school admins choose which plan fits their school."
                ),
                "tip": None,
            },
            {
                "title": "How enforcement works",
                "body": (
                    "Three layers keep locked features inaccessible:\n"
                    "1. Sidebar and mobile nav hide the menu items automatically.\n"
                    "2. Web pages redirect to /subscription with a banner explaining which feature is locked.\n"
                    "3. API endpoints return 402 Payment Required with the feature name so front-end code can show an upgrade prompt."
                ),
                "tip": None,
            },
            {
                "title": "Existing data is preserved",
                "body": (
                    "If you downgrade to a plan that doesn't include billing, your invoices aren't deleted — they just become inaccessible until "
                    "you upgrade again. Same for photos, timetables, etc. You never lose historical data."
                ),
                "tip": None,
            },
            {
                "title": "Super admin bypass",
                "body": (
                    "Super admins can access every feature on every tenant for support purposes, even if the tenant's plan doesn't include it. "
                    "This is intentional — support needs full visibility."
                ),
                "tip": None,
            },
        ],
        "examples": [
            {
                "title": "Example: a locked page",
                "body": (
                    "A teacher clicks Photos in an old bookmark. The page redirects to /subscription with the message "
                    "\"Photo Sharing is not included in your current plan.\" The school admin sees the banner, picks a plan "
                    "that includes Photo Sharing, and after activation the Photos link reappears in the sidebar."
                ),
            }
        ],
        "related": ["subscription", "settings", "subscription-plans"],
    },
    # ==================== SETTINGS ====================
    "settings": {
        "title": "Settings",
        "short": "Branding, features, terminology, and tenant preferences.",
        "icon": "cog",
        "roles": ["school_admin"],
        "category": "School Setup",
        "overview": "The Settings area is where you tweak how ClassUp looks and behaves for your school.",
        "steps": [
            {
                "title": "School info",
                "body": "Settings → School Info. Update name, address, phone, timezone, and upload a logo.",
                "tip": None,
            },
            {
                "title": "Feature toggles",
                "body": (
                    "Settings → Features. Some features are 'Plan-managed' — they're controlled by your subscription "
                    "plan and show as locked with a 'Plan-managed' label. These include Billing, Photo Sharing, "
                    "Document Sharing, Timetable, Subjects & Grading, and WhatsApp. To change them, go to Subscription "
                    "and switch to a plan that matches what you need. The non-plan-managed toggles (like report section "
                    "trackers: nap, bathroom, meals, etc.) you can flip yourself."
                ),
                "tip": "If a toggle is locked and you need it on, switch plans — don't ask support to enable it. Plans are the source of truth.",
            },
            {
                "title": "Branding",
                "body": "Settings → Branding. Change your primary and secondary colours. These affect email templates and the login page.",
                "tip": None,
            },
            {
                "title": "Terminology",
                "body": "Settings → Terminology. Switch labels like \"student\" ↔ \"child\", or \"class\" ↔ \"room\" to match your setting.",
                "tip": "Daycares often prefer \"child\" and \"room\"; schools prefer \"student\" and \"class\".",
            },
            {
                "title": "Billing settings",
                "body": "Settings → Billing. Set your currency, banking details, payment instructions, and configure recurring overdue reminders.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["billing"],
    },
    # ==================== PROFILE ====================
    "profile": {
        "title": "Your Profile",
        "short": "Update your personal details and change your password.",
        "icon": "user",
        "roles": ["school_admin", "super_admin"],
        "category": "Account",
        "overview": "Every user has a profile where they can update their own name, phone, language, and password.",
        "steps": [
            {
                "title": "Open your profile",
                "body": "Click your avatar top-right → Profile. Or visit /profile directly.",
                "tip": None,
            },
            {
                "title": "Update your details",
                "body": "Change your first name, last name, phone, language (English or Afrikaans), WhatsApp number, or opt-in for WhatsApp notifications. Click Save.",
                "tip": "Only a school admin can change your email — contact them if you need to.",
            },
            {
                "title": "Change your password",
                "body": "Enter your current password, then type a new one (min 8 characters) twice. Click Update Password.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": [],
    },
    # ============================================================
    # ==================== SUPER ADMIN ONLY =====================
    # ============================================================
    "tenants": {
        "title": "Managing Tenants",
        "short": "Create schools, edit their details, change their login URL slug.",
        "icon": "building",
        "roles": ["super_admin"],
        "category": "Platform",
        "overview": (
            "A tenant is one school or daycare on the platform. Each tenant is fully isolated — no school can see another's data."
        ),
        "steps": [
            {
                "title": "Create a new tenant",
                "body": (
                    "Admin → Tenants → + Add Tenant. Fill in name, contact details, education type. "
                    "The URL slug is auto-generated from the name — you can override it before saving."
                ),
                "tip": "The slug becomes part of the tenant's login URL (e.g. classup.co.za/sunshine-daycare).",
            },
            {
                "title": "Edit a tenant's slug",
                "body": (
                    "Admin → Tenants → [tenant] → Edit. The slug field is now editable. "
                    "Reserved names (login, students, dashboard, etc) are rejected automatically."
                ),
                "tip": "Changing the slug breaks any existing bookmarks to the old URL — warn the school first.",
            },
            {
                "title": "Deactivate a tenant",
                "body": "Edit the tenant → set Status to Inactive → Save. All users of that tenant are locked out until you reactivate.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["subscription-plans"],
    },
    "subscription-plans": {
        "title": "Subscription Plans",
        "short": "Create plans with feature toggles that automatically enforce access per tenant.",
        "icon": "credit-card",
        "roles": ["super_admin"],
        "category": "Platform",
        "overview": (
            "Plans define what features each tenant gets, at what price. Ticking a feature on a plan doesn't just "
            "document the tier — it automatically controls what tenants on that plan can actually access. The system "
            "enforces every feature toggle across sidebar, pages, and API simultaneously."
        ),
        "steps": [
            {
                "title": "Create a plan",
                "body": (
                    "Admin → Subscriptions → + Create Plan. Enter name, monthly + annual price, trial days, and tick the features "
                    "you want the plan to include. The description is auto-generated from the checked features."
                ),
                "tip": None,
            },
            {
                "title": "Features that are plan-gated",
                "body": (
                    "These six features are strictly enforced by the plan:\n"
                    "• Billing — invoices, payments, arrears reports\n"
                    "• Photo Sharing — the /photos gallery and uploads\n"
                    "• Document Sharing — the /documents library\n"
                    "• Timetable — the full timetable module\n"
                    "• Subjects & Grading — academic subjects + grading systems\n"
                    "• WhatsApp Notifications — outbound WhatsApp send API\n\n"
                    "Other toggles (attendance, messaging, announcements, reports, report section trackers) "
                    "aren't plan-gated — they're always available to every tenant."
                ),
                "tip": "Keep core features (attendance, messaging, reports) always on — they're what every school needs regardless of tier.",
            },
            {
                "title": "Edit a plan's features",
                "body": (
                    "Click Edit on any plan card. Toggle features on/off and save. Any tenant currently on that plan gets "
                    "the updated feature set applied the next time their subscription is re-synced (typically on their next page load). "
                    "New tenants selecting this plan get the current feature set immediately."
                ),
                "tip": "Features controlled by a plan are locked on the tenant's Settings page — they can't override. Plans are the single source of truth.",
            },
            {
                "title": "How enforcement actually works",
                "body": (
                    "When a tenant activates a plan, ClassUp copies the plan's features dict into the tenant's settings. "
                    "From then on, every request on that tenant runs through three enforcement layers: (1) sidebar + nav hides disabled items, "
                    "(2) web routes for disabled features redirect to /subscription with an upgrade banner, (3) API endpoints return "
                    "402 Payment Required JSON. Super admins bypass all three for support access."
                ),
                "tip": None,
            },
            {
                "title": "Extend a tenant's trial",
                "body": (
                    "Admin → Subscriptions → on any trialing tenant row, click Extend → pick 7, 14, 30, or 90 days → Submit. "
                    "The trial end date jumps forward. Suspended subscriptions are reactivated in the process."
                ),
                "tip": "Use this for concessions — e.g. a school needs another week to onboard students.",
            },
            {
                "title": "Delete a plan",
                "body": "Click Delete on a plan card. You can't delete a plan if any tenant is currently subscribed — first move them to another plan.",
                "tip": None,
            },
        ],
        "examples": [
            {
                "title": "Example: offering a Professional plan",
                "body": (
                    "Create a plan \"Professional\" at R999/month. Tick: Billing, Photo Sharing, Document Sharing, Timetable, "
                    "Subjects & Grading, WhatsApp Notifications. When any school selects this plan, all six modules "
                    "light up in their sidebar and become accessible to their teachers and parents. If they later downgrade "
                    "to a cheaper plan that doesn't include Billing, the /billing menu item disappears and /billing URLs "
                    "redirect to /subscription — but their existing invoices are preserved."
                ),
            },
            {
                "title": "Example: building a tiered structure",
                "body": (
                    "Free: (nothing premium ticked — just attendance, messaging, reports by default).\n"
                    "Essentials R299/mo: + Photo Sharing + Document Sharing.\n"
                    "Professional R999/mo: + Billing + Timetable + Subjects & Grading.\n"
                    "Enterprise R2,499/mo: + WhatsApp + API access (when added).\n"
                    "Each tier is strictly enforced — schools can only access what they're paying for."
                ),
            },
        ],
        "related": ["tenants", "locked-features"],
    },
    "eft-payments-admin": {
        "title": "EFT Payments (Manual Approval)",
        "short": "Set banking details and approve tenant EFT proofs of payment.",
        "icon": "credit-card",
        "roles": ["super_admin"],
        "category": "Platform",
        "overview": (
            "Tenants who prefer bank transfer over Paystack can pay by EFT and upload their proof of payment. "
            "You review their submissions in the EFT queue and approve or reject each one. Approving activates "
            "the tenant's subscription and extends their billing period; rejecting sends them a reason."
        ),
        "steps": [
            {
                "title": "Set the platform's banking details (do this first)",
                "body": (
                    "Admin → Platform Banking. Fill in bank name, account holder, account number, branch code, "
                    "account type (Cheque/Current), SWIFT/BIC, and reference instructions. Save. These details "
                    "are what tenants see when they choose Pay by EFT."
                ),
                "tip": "Make the reference instructions clear, e.g. 'Use your school name followed by the month, e.g. SUNSHINE-APR26'.",
            },
            {
                "title": "Find pending submissions",
                "body": (
                    "Admin → EFT Payments. The default view shows PENDING submissions. You'll see each row with "
                    "tenant, amount, reference, submission time, and a 'View PoP' link to open the uploaded file in a new tab."
                ),
                "tip": None,
            },
            {
                "title": "Verify the payment in your bank statement",
                "body": (
                    "Open the tenant's proof of payment, then check your bank account to confirm the money actually landed. "
                    "Match the amount and reference. Don't approve until you see the funds in your account."
                ),
                "tip": "PoPs can be faked easily — always reconcile with your own bank before approving.",
            },
            {
                "title": "Approve",
                "body": (
                    "Click Approve on the submission. A modal asks how many days to extend the subscription (default 30). "
                    "For monthly plans leave at 30; for quarterly use 90; for annual use 365. Submit. The tenant's "
                    "subscription flips to ACTIVE immediately, their current_period_end moves forward, and a platform "
                    "invoice is created (marked PAID, method=EFT) for revenue tracking."
                ),
                "tip": None,
            },
            {
                "title": "Reject with a reason",
                "body": (
                    "If the payment doesn't match (wrong amount, bad reference, can't find it in your bank, etc.) click Reject "
                    "and enter a clear reason. The tenant gets a notification with that exact reason so they know what to fix. "
                    "They can then resubmit."
                ),
                "tip": "Keep reasons actionable — 'Amount paid was R500, but your plan is R999 — please top up and resubmit.'",
            },
            {
                "title": "See history",
                "body": (
                    "Change the status filter to APPROVED or REJECTED to see past decisions. The 'Actions' column shows "
                    "the date of the decision instead of buttons."
                ),
                "tip": None,
            },
        ],
        "examples": [
            {
                "title": "Example: first-time monthly payment",
                "body": (
                    "Sunshine Daycare's trial ends today. Owner sees the 'Trial ended' banner and clicks Pay by EFT. "
                    "They transfer R999 and upload the proof with reference 'SUNSHINE-APR26'. You see it in the queue, "
                    "check your bank — yes, R999 arrived this morning with that reference. Click Approve, leave 30 days. "
                    "Sunshine's subscription is now ACTIVE until May 26, and your platform invoice log shows R999 PAID via EFT."
                ),
            }
        ],
        "related": ["subscription-plans", "tenants"],
    },
    "audit-log": {
        "title": "Audit Log & Live Activity",
        "short": "Who did what across the platform, with live view of online users.",
        "icon": "chart",
        "roles": ["super_admin"],
        "category": "Platform",
        "overview": (
            "ClassUp records every significant user action so you can see who did what, from where, "
            "and when. The audit log is configurable — you choose how aggressive the logging is and "
            "how long records are kept. There's also a live view that polls every 3 seconds to show "
            "who's online and what they're doing right now."
        ),
        "steps": [
            {
                "title": "Open the audit log",
                "body": (
                    "Admin → Audit Log. You'll see a filterable, paginated table of every recorded "
                    "event: when it happened, which user, which tenant, the action, method, path, "
                    "status code, and source IP address. Filter by action, search by user/tenant/path, "
                    "or restrict to the last hour / 24 hours / 7 days."
                ),
                "tip": "Use the CSV button to export the currently filtered view for spreadsheets or compliance reports.",
            },
            {
                "title": "Configure aggressiveness",
                "body": (
                    "Three levels, saved under Audit Configuration on the same page:\n"
                    "• MINIMAL — auth events (login/logout/failed-login/password change), permission denials "
                    "(401/402/403), and super-admin write operations. Use for low-volume audit trails.\n"
                    "• STANDARD (default) — all of the above PLUS every POST/PUT/DELETE across the platform. "
                    "The 'who changed what' level. Good for most deployments.\n"
                    "• VERBOSE — all of the above PLUS every GET request. View tracking — 'who saw what'. "
                    "Very high volume; only use if you need strict compliance logging."
                ),
                "tip": "Start at STANDARD and only escalate if you have a specific need. VERBOSE can generate millions of rows.",
            },
            {
                "title": "Configure retention",
                "body": (
                    "Set retention_days on the same page (default 90, range 1-3650). Events older than this "
                    "are deleted. Purging happens automatically on every app restart, and you can also trigger "
                    "it manually with the 'Purge old events now' button."
                ),
                "tip": None,
            },
            {
                "title": "Live activity view",
                "body": (
                    "Admin → Live Activity. Left panel: online users (anyone with audit activity in the last 5 min, "
                    "configurable to 60). Right panel: stream of the last hour's events with auto-refresh every 3 seconds. "
                    "New events highlight briefly so you can see them arrive. Pause the feed with the Pause button."
                ),
                "tip": "Leave this page open on a second monitor during a demo or onboarding session to watch what the new school is clicking.",
            },
            {
                "title": "Pause or disable logging",
                "body": (
                    "Set 'Enabled' to No on the config panel to stop writing new audit events without changing "
                    "retention or losing existing history. Useful during maintenance, backups, or if you want to "
                    "temporarily minimise DB writes."
                ),
                "tip": None,
            },
        ],
        "examples": [
            {
                "title": "Example: investigating a suspicious access",
                "body": (
                    "A school calls to say someone deleted a student. Open Audit Log, filter by the tenant name "
                    "and the action 'students.:id.delete', restrict to the last 24 hours. You see the entry — "
                    "user email, role, IP address, and exact timestamp. Drill into the user's other recent events "
                    "to see whether they did it accidentally while cleaning up, or something more concerning."
                ),
            },
            {
                "title": "Example: watching an onboarding session",
                "body": (
                    "A new school admin is doing their first login. Open Live Activity — their email appears under "
                    "'Online now' as they log in. The right panel shows every page they visit (dashboard, students, "
                    "classes, add-student form, save, etc.). If they get stuck, you can see exactly where and "
                    "follow up."
                ),
            },
        ],
        "related": ["tenants", "subscription-plans"],
    },
    "email-settings": {
        "title": "Email Configuration",
        "short": "Configure the email provider — SMTP or Resend — used for all platform emails.",
        "icon": "envelope",
        "roles": ["super_admin"],
        "category": "Platform",
        "overview": (
            "ClassUp can send emails via SMTP or Resend. You configure this once at the platform level; "
            "individual tenants inherit it (though the sender name shows the tenant's name)."
        ),
        "steps": [
            {
                "title": "Pick a provider",
                "body": "Admin → Email Settings. Choose SMTP or Resend.",
                "tip": "Resend is easier to set up and has better deliverability. SMTP is fine if you already have an SMTP server.",
            },
            {
                "title": "Fill in credentials",
                "body": (
                    "For Resend: enter your API key. "
                    "For SMTP: enter host, port (465 or 587), username, password, and whether to use TLS."
                ),
                "tip": None,
            },
            {
                "title": "Send a test email",
                "body": "Click Send Test Email. If it arrives, you're done. If not, check the error message — usually it's the credentials or a DNS issue on your domain.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": [],
    },
    "platform-stats": {
        "title": "Platform Stats & Revenue",
        "short": "See overall platform health: active tenants, revenue, invoices.",
        "icon": "chart",
        "roles": ["super_admin"],
        "category": "Platform",
        "overview": "The super admin dashboard shows platform-wide metrics and recent activity.",
        "steps": [
            {
                "title": "View the super admin dashboard",
                "body": "Admin → Dashboard. You'll see: total tenants, active tenants, total students across the platform, and revenue for the current month.",
                "tip": None,
            },
            {
                "title": "Browse platform invoices",
                "body": "Admin → Subscriptions → Recent Platform Invoices. See what you've billed each school and their payment status.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["subscription-plans"],
    },
    # ==================== PUSH NOTIFICATIONS (end-user) ====================
    "notifications": {
        "title": "Push notifications",
        "short": "Get instant alerts on your phone — messages, attendance, reports — even when ClassUp isn't open.",
        "icon": "bell",
        "roles": ["school_admin"],
        "category": "Daily Operations",
        "overview": (
            "Push notifications wake your phone/laptop when something happens in ClassUp — a parent replies "
            "to a message, a teacher marks your child absent, a report is finalised. You enable them once "
            "per device under Settings → Notifications. They work in the background even when the browser "
            "is closed, but they only fire for things meant for you."
        ),
        "steps": [
            {
                "title": "Open the Notifications settings",
                "body": (
                    "Click Settings in the sidebar → Notifications tab. The page shows the current status "
                    "of push for this device — one of: On, Off, Install first (iPhone only), Blocked, "
                    "or Not configured."
                ),
                "tip": "Each device is enrolled separately — your phone, tablet, and laptop all need to be enabled on their own.",
            },
            {
                "title": "Enable on Android / desktop",
                "body": (
                    "Tap Enable on this device. Your browser will ask permission — tap Allow. The button "
                    "switches to On and the device appears in the Enrolled devices list. Done."
                ),
                "tip": "If you accidentally click Block, you'll need to re-enable Notifications for this site in your browser's site settings; we can't re-prompt automatically.",
            },
            {
                "title": "Enable on iPhone (extra step)",
                "body": (
                    "Apple only allows push notifications for installed PWAs, not for Safari tabs. If the "
                    "page says \"Install first\":\n\n"
                    "1. Tap the Share button in Safari (square with up arrow)\n"
                    "2. Scroll down → Add to Home Screen\n"
                    "3. Open ClassUp from the home screen icon\n"
                    "4. Come back to Settings → Notifications and tap Enable\n\n"
                    "Once installed, ClassUp runs without Safari chrome and push works like any other iOS app."
                ),
                "tip": "iOS Chrome/Firefox/Edge can't install PWAs — they're WebKit wrappers and would produce a useless bookmark. Use Safari for the install step.",
            },
            {
                "title": "Send a test notification",
                "body": (
                    "After enabling, tap Send test notification. A notification will pop on every device "
                    "you've enrolled. If it doesn't arrive within a few seconds, check that the device's "
                    "system notification settings allow notifications from your browser."
                ),
                "tip": None,
            },
            {
                "title": "Turn off on a specific device",
                "body": (
                    "On any device with push enabled, go to Settings → Notifications and tap "
                    "\"Turn off on this device.\" The other enrolled devices keep working."
                ),
                "tip": None,
            },
        ],
        "examples": [
            {
                "title": "What you'll get pushed",
                "body": (
                    "Notifications fire for actual events affecting you: a new direct message, an attendance "
                    "absence alert for your child, a report finalised, an invoice issued. We don't send "
                    "marketing pushes or general announcements unless you explicitly opted in."
                ),
            },
        ],
        "related": [],
    },
    # ==================== PAYMENT GATEWAYS (super admin) ====================
    "payment-gateways": {
        "title": "Payment gateways (admin)",
        "short": "Pick + configure the card/EFT payment gateway for this country's instance — Yoco for SA, Paynow for Zim.",
        "icon": "currency",
        "roles": ["super_admin"],
        "category": "Platform",
        "overview": (
            "Each ClassUp deployment is country-specific, so each instance runs ONE payment gateway "
            "appropriate for its market. South African instance uses Yoco; Zimbabwean instance uses "
            "Paynow; you can add more providers as you deploy to new countries. The manual EFT-with-POP "
            "flow always remains as a universal fallback regardless of what's configured here."
        ),
        "steps": [
            {
                "title": "Open Payment Gateways",
                "body": (
                    "Sign in as super admin → sidebar → <strong>Payment Gateways</strong>. The status "
                    "card shows the currently active provider (or 'Not configured' on first visit), "
                    "plus a provider picker below."
                ),
                "tip": "On a fresh deployment, no gateway is active — tenants can only pay via EFT-with-POP until you finish this setup.",
            },
            {
                "title": "Pick the provider",
                "body": (
                    "Click the radio for the gateway you want to enable:\n\n"
                    "• <strong>Yoco</strong> — South African card payments. Cards, instant EFT (Ozow), "
                    "mobile wallets (SnapScan). Per-transaction pricing, no monthly fee.\n"
                    "• <strong>Paynow (Zimbabwe)</strong> — EcoCash, OneMoney, ZIPIT, Visa/MasterCard. "
                    "Required for Zim instance because EcoCash is the dominant payment method.\n"
                    "• <strong>None</strong> — disables card payments entirely. Tenants only see EFT-with-POP."
                ),
                "tip": "Picking 'None' is the right choice if you're spinning up a new instance and don't have the gateway credentials yet. EFT keeps working in the meantime.",
            },
            {
                "title": "Enter credentials",
                "body": (
                    "Each provider has its own credential form:\n\n"
                    "<strong>Yoco</strong> needs two fields, both from the Yoco Business Portal:\n"
                    "• Secret key — from <em>Developer → API Keys</em>. Starts with <code>sk_live_</code> "
                    "or <code>sk_test_</code>.\n"
                    "• Webhook secret — generated when you register the webhook URL "
                    "in <em>Developer → Webhooks</em>. Starts with <code>whsec_</code>.\n\n"
                    "<strong>Paynow</strong> needs the Integration ID and Integration Key from your "
                    "Paynow Sellers Dashboard → <em>Receive Payments → 3rd Party API</em>."
                ),
                "tip": "Use TEST keys (sk_test_ for Yoco) until you've verified the flow end-to-end. Switch to LIVE keys before going to production.",
            },
            {
                "title": "Register the webhook URL",
                "body": (
                    "Below the credentials, the page shows a webhook URL like "
                    "<code>https://your-instance.com/api/v1/yoco/webhook</code>. Copy it, then in the "
                    "gateway's dashboard:\n\n"
                    "• <strong>Yoco</strong>: Developer → Webhooks → Add endpoint → paste URL → "
                    "subscribe to <em>payment.succeeded</em> and <em>payment.failed</em>.\n"
                    "• <strong>Paynow</strong>: Receive Payments → set this as the Result URL.\n\n"
                    "Without the webhook, payments still happen but ClassUp never finds out — the "
                    "platform invoice stays PENDING forever."
                ),
                "tip": None,
            },
            {
                "title": "Test the connection",
                "body": (
                    "Click <strong>Test connection</strong> before saving. ClassUp sends a "
                    "low-impact API call (an intentionally-invalid checkout request that just "
                    "verifies the secret key is accepted) and reports success or failure."
                ),
                "tip": "If the test fails with 401, the secret key is wrong. If it times out, check your firewall isn't blocking outbound HTTPS to the gateway.",
            },
            {
                "title": "Save and verify end-to-end",
                "body": (
                    "Click <strong>Save</strong>. Status badge turns green (<em>Active</em>). Then "
                    "as a SCHOOL_ADMIN test user, go to /subscription — the Pay-by-card option "
                    "should now show. Click <em>Pay by card</em> on any pending invoice, complete "
                    "the gateway checkout, and watch the invoice flip to PAID automatically once "
                    "the webhook fires (a few seconds)."
                ),
                "tip": "If you don't have a pending invoice for testing, create a new tenant under Admin → Tenants → Add Tenant — they get a trial subscription with a pending invoice you can pay through.",
            },
        ],
        "examples": [
            {
                "title": "Pausing card payments without deleting credentials",
                "body": (
                    "Open Payment Gateways → untick 'Enabled' → Save. The provider stays selected "
                    "and credentials are preserved, but tenants only see EFT on /subscription. Useful "
                    "for short maintenance windows or if you suspect the gateway is having problems."
                ),
            },
            {
                "title": "Switching providers (e.g. Yoco → Stripe later)",
                "body": (
                    "Pick the new provider's radio → fill in the new credentials → Save. The old "
                    "provider's credentials are dropped on switch. Any in-flight checkouts started "
                    "with the old provider will still complete and webhook through, but new "
                    "payments use the new provider."
                ),
            },
        ],
        "related": ["platform-settings"],
    },
    # ==================== PLATFORM SETTINGS (super admin) ====================
    "platform-settings": {
        "title": "Platform settings (admin)",
        "short": "Configure platform defaults that new tenants inherit on signup — currency, country, language, timezone, support email.",
        "icon": "settings",
        "roles": ["super_admin"],
        "category": "Platform",
        "overview": (
            "Platform Settings is the place where you, as the platform operator, set the defaults every "
            "new tenant will start with. A school in Lagos shouldn't have to change ZAR to NGN as its "
            "first task — set NGN as the platform default and every new school you onboard signs up "
            "with the right currency from the first click.\n\n"
            "These defaults DO NOT migrate existing tenants. Schools already on the platform keep "
            "whatever they signed up with. The settings only affect tenants created after you save."
        ),
        "steps": [
            {
                "title": "Open Platform Settings",
                "body": (
                    "Sign in as super admin → sidebar → <strong>Platform Settings</strong>. You'll see "
                    "two cards:\n\n"
                    "• Platform identity — the brand name, support email, and phone shown in emails and "
                    "help docs.\n"
                    "• Defaults for new tenants — currency, country, language, timezone."
                ),
                "tip": "If you're running ClassUp under a white-label brand, this is where you set the visible name. The platform name is used in welcome emails and the help pages.",
            },
            {
                "title": "Set the defaults that match your market",
                "body": (
                    "For South Africa: ZAR / ZA / English / Africa/Johannesburg.\n"
                    "For Kenya: KES / KE / English / Africa/Nairobi.\n"
                    "For UK: GBP / GB / English / Europe/London.\n\n"
                    "Pick from the dropdowns. The timezone field accepts any IANA name — the dropdown "
                    "lists the common ones for the African + global markets we support."
                ),
                "tip": "Currency uses the ISO 4217 code (3 letters). Country uses ISO 3166 alpha-2 (2 letters). Language must be one of the languages translations are available for (currently English and Afrikaans).",
            },
            {
                "title": "Save and confirm",
                "body": (
                    "Tap <strong>Save platform settings</strong>. A success toast confirms it landed. "
                    "From now on, when you create a new tenant from <em>Admin → Tenants → + Add</em>, "
                    "the new school's settings page will show these as the pre-selected values. The "
                    "school admin can still change them on their own settings page."
                ),
                "tip": None,
            },
        ],
        "examples": [
            {
                "title": "Migrating an existing tenant to the new default",
                "body": (
                    "Platform Settings only affect new tenants. If a school signed up two months ago "
                    "with ZAR and you need them on USD, edit the tenant directly: Admin → Tenants → "
                    "click the school → Edit Settings. There's no bulk-migrate button (intentional — "
                    "changing currency on a tenant with existing invoices is risky and should be a "
                    "deliberate decision per school)."
                ),
            },
        ],
        "related": ["push-setup"],
    },
    # ==================== VAPID SETUP (super admin) ====================
    "whatsapp-setup": {
        "title": "WhatsApp bot setup (admin)",
        "short": "Wire the Meta Cloud API to ClassUp so parents and teachers can interact with the platform over WhatsApp.",
        "icon": "chat",
        "roles": ["super_admin"],
        "category": "Platform",
        "overview": (
            "This is the Phase 1 setup — proves the WhatsApp pipeline works end-to-end.\n\n"
            "Once configured, every message a user sends to your business WhatsApp number will "
            "arrive at ClassUp's webhook, get logged, and receive a canned auto-reply so the "
            "sender knows the bot is alive. Real conversation flows (menus, balance queries, "
            "log-an-absence) land in later phases. Nothing you set up here has to change when "
            "those ship — this is the foundation."
        ),
        "steps": [
            {
                "title": "Prerequisites from Meta",
                "body": (
                    "Before opening ClassUp's UI, you need four things from your Meta Developer Console:\n\n"
                    "1. A verified Business Portfolio (you have this — that's why we're on this page).\n"
                    "2. A WhatsApp Business App inside that portfolio with a phone number registered.\n"
                    "3. A permanent System User access token with the whatsapp_business_messaging + "
                    "whatsapp_business_management permissions. Temporary tokens work for testing but "
                    "expire in 24 hours — always use System User tokens in production.\n"
                    "4. The App Secret from your Meta App → Settings → Basic."
                ),
                "tip": "System User tokens are made in Business Settings → System Users. Assign the token to your WhatsApp Business App with 'Manage' access.",
            },
            {
                "title": "Fill in the four credentials",
                "body": (
                    "Sign in as super admin → sidebar → <strong>WhatsApp Settings</strong>. Fill in:\n\n"
                    "• <strong>Phone number ID</strong> — Meta's internal ID for your WhatsApp phone number "
                    "(from Developer Console → WhatsApp → API Setup). Not the actual +XX phone number.\n"
                    "• <strong>Business account ID</strong> — the WABA ID from the same page (optional, "
                    "used for template ops later).\n"
                    "• <strong>Access token</strong> — the System User token you generated.\n"
                    "• <strong>Verify token</strong> — pick any random string and keep a copy: you'll paste "
                    "the same value into Meta's webhook config on the next step, and after saving ClassUp "
                    "only shows its last 4 characters.\n"
                    "• <strong>App secret</strong> — from Meta App → Settings → Basic. Required: every "
                    "webhook payload must carry a valid HMAC signature made with it, and without it ClassUp "
                    "rejects all incoming WhatsApp messages.\n\n"
                    "Click <strong>Save</strong>. Status badge should turn green (<em>Configured</em>)."
                ),
                "tip": "You can later change the verify token, phone number ID, or business account ID without re-entering the secrets — leaving a password field as ******** preserves the existing value.",
            },
            {
                "title": "Test the connection",
                "body": (
                    "Click <strong>Test connection</strong>. ClassUp fetches your phone number info "
                    "from Meta's Graph API — cheap, safe, doesn't send a message. On success you'll "
                    "see something like <em>\"OK — connected to +27 82 123 4567 (ClassUp)\"</em>.\n\n"
                    "Common failures:\n"
                    "• <strong>401 Unauthorised</strong> — access token wrong or expired. Regenerate.\n"
                    "• <strong>404 Not found</strong> — phone number ID wrong.\n"
                    "• <strong>Timeout</strong> — firewall or network issue reaching graph.facebook.com."
                ),
                "tip": None,
            },
            {
                "title": "Register the webhook with Meta",
                "body": (
                    "On the WhatsApp Settings page, copy the two values from the <strong>Webhook URL</strong> panel:\n\n"
                    "1. Copy the <strong>Callback URL</strong> — it looks like "
                    "<code>https://your-instance.com/api/v1/whatsapp/webhook</code>.\n"
                    "2. Use the <strong>Verify token</strong> you chose (the panel only shows its last 4 characters).\n\n"
                    "In Meta Developer Console → WhatsApp → Configuration → Webhook → <strong>Edit</strong>:\n"
                    "• Paste the Callback URL.\n"
                    "• Paste the Verify token (same value in both places).\n"
                    "• Click <strong>Verify and Save</strong>. Meta calls our webhook — should turn green.\n"
                    "• Under Webhook Fields, <strong>Subscribe</strong> to the <code>messages</code> field."
                ),
                "tip": "If \"Verify and Save\" fails: check that the two verify tokens match exactly (case-sensitive), and that your ClassUp instance is publicly reachable from the internet (not localhost).",
            },
            {
                "title": "Send a test message",
                "body": (
                    "On the WhatsApp Settings page, scroll to <strong>Send a test message</strong>. "
                    "Enter a recipient phone number in E.164 format (e.g. +27821234567), pick the "
                    "<code>welcome</code> template, and click <strong>Send test</strong>.\n\n"
                    "The recipient should get the WhatsApp within a few seconds.\n\n"
                    "<strong>Sandbox note</strong>: during Meta's sandbox mode (before you request "
                    "production access), only phone numbers on your allow-list can receive messages. "
                    "Add test numbers in Meta Developer Console → WhatsApp → API Setup."
                ),
                "tip": None,
            },
            {
                "title": "Verify inbound (the real proof)",
                "body": (
                    "Now the fun part — <strong>send a WhatsApp from your phone to your business "
                    "number</strong>. Within a few seconds:\n\n"
                    "1. You'll see the message appear in the <strong>Recent inbound messages</strong> "
                    "table on the WhatsApp Settings page (auto-refreshes every 10 seconds).\n"
                    "2. Your phone will receive an auto-reply: <em>\"Hi &lt;your name&gt;, ClassUp "
                    "received your message. Full WhatsApp features are on the way…\"</em>\n\n"
                    "That's the whole POC. Pipeline verified in both directions. Real bot flows "
                    "(menus, balance queries, log-an-absence, etc.) will build on this in later phases."
                ),
                "tip": "If your number is registered as a user in ClassUp (users.whatsapp_phone), the auto-reply greets you by name. Otherwise it says 'Hi there!' — still confirms the pipeline works, just means the sender isn't linked to a ClassUp account.",
            },
        ],
        "examples": [
            {
                "title": "Adding a test phone number to Meta's allow-list",
                "body": (
                    "Meta Developer Console → WhatsApp → API Setup → Recipient phone numbers → "
                    "Add phone number → enter in E.164 → verify with the code Meta sends. "
                    "Repeat for every test number. Once you request production access + Meta approves, "
                    "the allow-list disappears and you can message anyone."
                ),
            },
        ],
        "related": ["push-setup"],
    },
    "push-setup": {
        "title": "Set up push notifications (admin)",
        "short": "Generate VAPID keys once so the platform can send web push notifications.",
        "icon": "bell",
        "roles": ["super_admin"],
        "category": "Platform",
        "overview": (
            "Web Push uses VAPID — a signed JWT that authenticates the server to push services like FCM "
            "and Apple's APNs. You generate one keypair per platform (not per tenant), and it's used for "
            "every push send across every school. Without this, every user's Settings → Notifications page "
            "shows \"Not configured\"."
        ),
        "steps": [
            {
                "title": "Generate the keypair (UI)",
                "body": (
                    "Sign in as super admin → click <strong>Push Settings</strong> in the sidebar. You'll see "
                    "the current status (Not configured on first visit) and a card with a single field — your "
                    "contact email (something like admin@your-platform.co.za).\n\n"
                    "Type the email → tap <strong>Generate keypair</strong>. The page refreshes with status "
                    "<em>Configured</em>, shows the public key prefix, and your subscription counters (0 at "
                    "this point). Done — every user can now enable push from their own Notifications settings."
                ),
                "tip": "The contact email is what push services (FCM, APNs, Mozilla) use if they need to reach you about delivery issues. It's stored in the VAPID JWT as `mailto:<email>`.",
            },
            {
                "title": "Generate the keypair (CLI alternative)",
                "body": (
                    "If you'd rather use a shell — say, automating tenant provisioning — there's a script that "
                    "does exactly what the UI does:\n\n"
                    "    python scripts/generate_vapid_keys.py --subject mailto:admin@your-domain.com\n\n"
                    "The CLI and the UI both write to the same row (system_settings.vapid_config) so they're "
                    "interchangeable. Pick whichever is more convenient."
                ),
                "tip": "The private key MUST be SEC1 PEM (starts with -----BEGIN EC PRIVATE KEY-----). Both the UI and CLI produce this format. Do NOT replace it with a PKCS8 key — py_vapid will reject it.",
            },
            {
                "title": "Verify it took",
                "body": (
                    "On the Push Settings page after generation:\n"
                    "• Status badge shows <strong>Configured</strong>\n"
                    "• Public key shows a base64url prefix\n"
                    "• Generated timestamp shows just now\n\n"
                    "Then have any tenant user open Settings → Notifications. The page should show "
                    "<em>Off — tap Enable</em> instead of <em>Not configured</em>."
                ),
                "tip": None,
            },
            {
                "title": "Change the contact email",
                "body": (
                    "If your contact email changes, you can update it without rotating the keypair. On "
                    "Push Settings → <strong>Update contact email</strong>, type the new address and Save. "
                    "Existing subscriptions keep working — only the VAPID JWT's `sub` claim changes on "
                    "future sends."
                ),
                "tip": None,
            },
            {
                "title": "Rotate the keypair (rare, destructive)",
                "body": (
                    "Push Settings → <strong>Danger zone — rotate keypair</strong>. The page shows the count "
                    "of active subscriptions that will be invalidated and a checkbox you must tick to enable "
                    "the rotate button. Tap Rotate → confirm dialog → done.\n\n"
                    "Every affected user's device drops to Off on their Notifications page and they have to "
                    "tap Enable again on each device. No automatic re-subscribe — the public key changed, so "
                    "the old subscription record is meaningless."
                ),
                "tip": "Only rotate if the private key has been compromised or you're consolidating from a test deployment. Routine rotation has no security benefit and just annoys your users.",
            },
        ],
        "examples": [
            {
                "title": "First-time setup, end to end",
                "body": (
                    "1. Sign in as super admin.\n"
                    "2. Sidebar → Push Settings.\n"
                    "3. Enter your contact email (admin@your-platform.co.za) → Generate keypair.\n"
                    "4. As a test user (parent or teacher), open Settings → Notifications → Enable on this device → Allow.\n"
                    "5. Back as super admin, refresh Push Settings — Subscriptions counter is now 1.\n"
                    "6. As the test user, tap Send test notification. The notification fires.\n"
                    "Total time: under 2 minutes."
                ),
            },
        ],
        "related": [],
    },

    # ==================== PARENT TOPICS (2026-10-09 redesign) ====================
    # Six topics shaped around the actual things a parent does on the
    # app. Scoped ``roles=["parent"]`` — teacher / admin / super_admin
    # all layer on top via visible_role_keys().

    "parent-attendance": {
        "title": "Checking your child's attendance",
        "short": "See which days your child was present, absent, late or excused.",
        "icon": "calendar",
        "roles": ["parent"],
        "category": "For parents",
        "overview": (
            "Your dashboard shows this week's attendance at a glance. "
            "The Attendance page shows the full history, with the reason noted when it's absence or excused."
        ),
        "steps": [
            {
                "title": "Open the dashboard",
                "body": "Log in at classup.co.za. The Attendance tile under 'This week' shows a quick total.",
                "tip": "If you have more than one child, use the selector at the top of the dashboard to switch.",
            },
            {
                "title": "See the full record",
                "body": "Click Attendance in the sidebar. Each row shows the date, status, and (if there is one) the teacher's note.",
                "tip": None,
            },
            {
                "title": "Dispute a mark",
                "body": "If you think the school marked your child incorrectly, use 'Report an absence' from the dashboard (or message the teacher). The school can override.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["parent-report-absence", "parent-messaging"],
    },

    "parent-report-absence": {
        "title": "Reporting an absence",
        "short": "Let the school know your child will be away — today, tomorrow or for several days.",
        "icon": "chat",
        "roles": ["parent"],
        "category": "For parents",
        "overview": (
            "'Report an absence' (on your dashboard and your child's Attendance page) tells the class teacher and the school office. "
            "The day shows as 'Reported' until the teacher takes the register — the teacher's register is the final word."
        ),
        "steps": [
            {
                "title": "Open the form",
                "body": "Tap 'Report an absence' under Quick actions, or on your child's Attendance page.",
                "tip": None,
            },
            {
                "title": "Choose the days and a reason",
                "body": "Today, Tomorrow, or Several days (up to 15 school days; weekends and school holidays are left out). You can also report up to 5 school days back. Add a note if the teacher should know something — only the class teacher and the office see it.",
                "tip": "For longer absences, message the school office instead.",
            },
            {
                "title": "Tell the school",
                "body": "You get a receipt, and the report appears under 'Reported absences' on the Attendance page.",
                "tip": "Plans changed? Tap Withdraw on the Attendance page — any day the teacher hasn't registered yet is dropped.",
            },
        ],
        "examples": [],
        "related": ["parent-attendance", "parent-messaging"],
    },

    "parent-invoices": {
        "title": "Viewing and paying invoices",
        "short": "See what's owed, download the PDF, or pay online when your school supports it.",
        "icon": "currency",
        "roles": ["parent"],
        "category": "For parents",
        "overview": (
            "Invoices appear on your dashboard under 'Needs your attention' when they're due within 7 days or already overdue. "
            "The Invoices page shows every invoice (paid and unpaid) with a running balance."
        ),
        "steps": [
            {
                "title": "See what's owed",
                "body": "The dashboard shows the next invoice due. Click 'View invoice' for the full PDF.",
                "tip": None,
            },
            {
                "title": "Pay online",
                "body": "If your school has online payments turned on, tap 'Pay now' to go to the hosted checkout. You'll be redirected back when done.",
                "tip": "If 'Pay now' isn't shown, your school is EFT-only — the invoice PDF carries the banking details.",
            },
            {
                "title": "Record a payment yourself",
                "body": "If you paid by cash or EFT and the school hasn't marked it yet, message the office with your proof of payment. The office updates the invoice, and you get a receipt by email + WhatsApp.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["parent-messaging", "parent-whatsapp"],
    },

    "parent-events-rsvp": {
        "title": "RSVP-ing to school events",
        "short": "Confirm whether you'll attend parent meetings, sports fixtures, outings, and more.",
        "icon": "calendar",
        "roles": ["parent"],
        "category": "For parents",
        "overview": (
            "Events your child is invited to appear in your Events tab. When an RSVP is pending, the dashboard surfaces it under 'Needs your attention'. "
            "You can also RSVP from the email invitation (it includes a one-tap link) or from WhatsApp."
        ),
        "steps": [
            {
                "title": "From the dashboard",
                "body": "Tap one of the three buttons on the event card: Yes, Maybe, or Can't make it. Your choice is saved immediately and the school sees it.",
                "tip": None,
            },
            {
                "title": "From the email",
                "body": "Each event email has three buttons at the bottom. Clicking one records your RSVP without needing to log in — the link is signed and expires on the event day.",
                "tip": None,
            },
            {
                "title": "Change your mind",
                "body": "RSVP as often as you want — the latest answer wins. Open the event (Events tab) and pick a different response.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["parent-whatsapp", "parent-messaging"],
    },

    "parent-whatsapp": {
        "title": "Using ClassUp on WhatsApp",
        "short": "Turn WhatsApp on, ask questions, and opt out when you want to.",
        "icon": "chat",
        "roles": ["parent"],
        "category": "For parents",
        "overview": (
            "When WhatsApp is turned on, ClassUp sends attendance alerts, invoices and event reminders to your mobile — "
            "and you can chat back to the school assistant to check your child's balance or get a copy of the latest report, right in WhatsApp."
        ),
        "steps": [
            {
                "title": "Turn it on",
                "body": "You can turn WhatsApp on from Profile → 'Receive WhatsApp notifications'. Make sure your mobile number is the same one you use for WhatsApp.",
                "tip": "You can also opt in at signup — the WhatsApp box on the registration page does the same thing.",
            },
            {
                "title": "Try the assistant",
                "body": "Message the school's WhatsApp number from your phone. Ask 'What's my balance?' or 'When is the next event?'. The assistant replies in seconds.",
                "tip": None,
            },
            {
                "title": "Opt out any time",
                "body": "Reply STOP in WhatsApp (or any variation — 'please stop', 'unsubscribe', 'optout'). You'll stop receiving WhatsApp messages immediately. Reply START to turn it back on.",
                "tip": None,
            },
        ],
        "examples": [
            {
                "title": "What the assistant can answer",
                "body": (
                    "- 'What's my balance?' — total owed plus unpaid invoices\n"
                    "- 'How was Sarah's attendance?' — last week's record\n"
                    "- 'Send me the latest report' — PDF arrives on WhatsApp\n"
                    "- 'When's the next event?' — upcoming announcements\n"
                    "- 'Who's Sipho's teacher?' — class + teacher contact"
                ),
            },
        ],
        "related": ["parent-profile", "parent-report-absence"],
    },

    "parent-profile": {
        "title": "Managing your profile and notifications",
        "short": "Change your name, phone, language, and which channels you receive updates on.",
        "icon": "settings",
        "roles": ["parent"],
        "category": "For parents",
        "overview": (
            "Your Profile is where you keep your contact details current and pick which channels you'd like updates on. "
            "You can turn email off, turn WhatsApp off, or both — the school still sees your messages on the dashboard."
        ),
        "steps": [
            {
                "title": "Open Profile",
                "body": "Click your initials in the top-right, then Profile.",
                "tip": None,
            },
            {
                "title": "Update your contact details",
                "body": "Change your name, phone number, or language. Save Changes.",
                "tip": "Changing your mobile here doesn't automatically change your WhatsApp number — update both if they're the same.",
            },
            {
                "title": "Pick notification channels",
                "body": "Two tick-boxes at the bottom: 'Receive email notifications' and 'Receive WhatsApp notifications'. Turn either off and the school's automated updates stop coming to that channel.",
                "tip": "You still see everything in-app on the dashboard — opting out of email doesn't opt you out of knowing.",
            },
            {
                "title": "Change your password",
                "body": "Below Profile, there's a separate 'Change Password' card. Enter your current password + a new one. Save.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["parent-whatsapp"],
    },

    "parent-messaging": {
        "title": "Messaging the teacher or office",
        "short": "Send a note to your child's teacher, the class, or the school office.",
        "icon": "chat",
        "roles": ["parent"],
        "category": "For parents",
        "overview": (
            "Use Messages to start a thread with your child's teacher or the school office. Replies land in your inbox and (if you opted in) WhatsApp."
        ),
        "steps": [
            {
                "title": "Open Messages",
                "body": "Click Messages in the sidebar. 'New Message' starts a fresh thread.",
                "tip": None,
            },
            {
                "title": "Pick the recipient",
                "body": "Choose the student the message is about, then pick who to message (teacher, class, office).",
                "tip": "If the dropdown is empty, your child doesn't have a teacher assigned yet — contact the school.",
            },
            {
                "title": "Send + follow up",
                "body": "Type the message, send. You'll see the reply in the same thread.",
                "tip": None,
            },
        ],
        "examples": [],
        "related": ["parent-report-absence", "parent-whatsapp"],
    },
}


def visible_role_keys(role: str) -> set[str]:
    """Which topic-role keys should a given User.role see?

    2026-10-09 redesign: role filtering is now layered so each role
    sees everything it has permission to use.

    - super_admin → every topic
    - school_admin → school_admin + teacher + parent topics
    - teacher     → teacher + parent topics
    - parent      → parent topics only

    The ``roles`` array on each topic in ``HELP_TOPICS`` names the
    LOWEST role that should see the topic. "A school admin can also
    do what a teacher can do" is modelled by letting a school admin
    see topics marked ``roles=["teacher"]`` too.
    """
    normalised = str(role or "").upper()
    if normalised == "SUPER_ADMIN":
        return {"super_admin", "school_admin", "teacher", "parent"}
    if normalised == "SCHOOL_ADMIN":
        return {"school_admin", "teacher", "parent"}
    if normalised == "TEACHER":
        return {"teacher", "parent"}
    if normalised == "PARENT":
        return {"parent"}
    # Unknown role → safest default is parent-only.
    return {"parent"}


def get_topics_for_role(role: str) -> list[dict[str, Any]]:
    """Return topics visible to a given role, with their slug attached."""
    visible = visible_role_keys(role)
    result = []
    for slug, topic in HELP_TOPICS.items():
        topic_roles = set(topic.get("roles") or [])
        if topic_roles & visible:
            result.append({**topic, "slug": slug})
    return result


def get_topic(slug: str) -> dict[str, Any] | None:
    """Return a single topic by slug, or None."""
    topic = HELP_TOPICS.get(slug)
    if not topic:
        return None
    return {**topic, "slug": slug}


def get_related_topics(slugs: list[str]) -> list[dict[str, Any]]:
    """Return topic metadata for a list of slugs (skipping unknown ones)."""
    return [
        {**HELP_TOPICS[s], "slug": s}
        for s in slugs
        if s in HELP_TOPICS
    ]
