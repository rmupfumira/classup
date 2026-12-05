"""Synthetic school documents for QA of the school-documents feature and the
WhatsApp assistant on staging. Everything here is made up; the school is
fictional ("Greenfield Primary School").

    python docs/test-documents/make_qa_handbook.py

Writes, next to this script:
- Greenfield-Parent-Handbook-2027.docx  (16 sections, one fee table)
- Greenfield-Sports-Day-Notice-2027.docx (overrides Friday closing on the day)
The matching QA prompts are in QA-WhatsApp-prompts.md.
"""

from pathlib import Path

from docx import Document
from docx.shared import Pt

HERE = Path(__file__).resolve().parent
SCHOOL = "Greenfield Primary School"


def _doc(title: str, intro: str) -> Document:
    d = Document()
    d.styles["Normal"].font.name = "Calibri"
    d.styles["Normal"].font.size = Pt(11)
    d.add_heading(title, level=0)
    d.add_paragraph(intro)
    return d


def _section(d, heading, *paras, bullets=()):
    d.add_heading(heading, level=1)
    for p in paras:
        d.add_paragraph(p)
    for b in bullets:
        d.add_paragraph(b, style="List Bullet")


def _table(d, header, rows):
    t = d.add_table(rows=1, cols=len(header))
    t.style = "Table Grid"
    for i, h in enumerate(header):
        t.rows[0].cells[i].text = h
    for r in rows:
        cells = t.add_row().cells
        for i, v in enumerate(r):
            cells[i].text = v


def handbook() -> Document:
    d = _doc(f"{SCHOOL} Parent Handbook 2027",
             "This handbook applies from 13 January 2027. The school office is open on school "
             "days from 07:15 to 15:30 (office@greenfield.example, 021 000 0000).")

    _section(d, "School hours",
             "The gates open at 07:00. Registration is at 07:40 and lessons start at 07:45.",
             "Grade R to Grade 3 finish at 13:30 from Monday to Thursday. Grade 4 to Grade 7 "
             "finish at 14:30 from Monday to Thursday.",
             "On Fridays all grades finish at 12:45.",
             "On the last day of each term school closes at 11:00.")

    _section(d, "Term dates 2027",
             "Term 1: 13 January to 27 March. Term 2: 7 April to 26 June. "
             "Term 3: 21 July to 2 October. Term 4: 12 October to 8 December.",
             "Half-term breaks: 13 and 14 February, 8 May, 28 August and 6 November. The "
             "school is closed on public holidays.")

    _section(d, "Absence and late arrival",
             "If your child is absent, please tell the office before 08:30 on the day, by phone "
             "or by replying on WhatsApp.",
             "A doctor's note is required after three consecutive days of absence, and for any "
             "absence on a test or exam day.",
             "Learners arriving after 07:50 sign in at the office and are marked late. Three "
             "late arrivals in a term lead to a meeting with the grade head.")

    _section(d, "Uniform",
             "Full uniform is worn every day except on announced civvies days.",
             "Summer (Term 1 and Term 4): bottle-green golf shirt with the school badge, grey "
             "shorts or grey skort, white ankle socks, black school shoes.",
             "Winter (Term 2 and Term 3): long-sleeved white shirt, school tie, bottle-green "
             "V-neck jersey, grey trousers or grey skirt with green tights, black school shoes. "
             "The green school blazer is compulsory from Grade 4 in winter.",
             "Sports: house T-shirt, green sports shorts and white trainers, on PE days only. "
             "A wide-brimmed green school hat is compulsory outdoors in Term 1 and Term 4.",
             "Every item must be labelled with the learner's name. Hair longer than the collar "
             "is tied back; no make-up, nail polish or jewellery except one small stud per ear.")

    _section(d, "Sick children and medication",
             "Please keep your child at home if they are unwell. Children with a fever must stay "
             "home until they have been fever-free for 24 hours without medicine. Children with "
             "vomiting or diarrhoea stay home for 48 hours after the last episode.",
             "If a child becomes ill at school we phone a parent and ask that the child be "
             "collected within one hour.",
             "Staff give medicine only with a signed medication form, in the original labelled "
             "container, handed in at the office. Learners may carry their own asthma pump or "
             "allergy pen with a signed form.",
             "Tell the office within 48 hours about any contagious illness such as chickenpox, "
             "measles, mumps or head lice.")

    _section(d, "Allergies and food",
             "Greenfield is a nut-free school: no nuts, peanut butter or Nutella, including in "
             "birthday treats.",
             "The tuck shop is open at first break (10:00) on Monday, Wednesday and Friday. "
             "Learners pay with the ClassUp tuck card; cash is not accepted.",
             "Birthday treats are welcome on Fridays only; please send individually wrapped, "
             "nut-free items.")

    _section(d, "School fees",
             "Fees are invoiced per term and are due by the 7th day of the term. Parents can see "
             "their balance, invoices and statements on ClassUp or ask the WhatsApp assistant.",
             "Fees for 2027 per term:")
    _table(d, ("Grade", "Fees per term"),
           (("Grade R", "R 9 800"), ("Grade 1–3", "R 11 200"), ("Grade 4–7", "R 12 600")))
    d.add_paragraph("A 5% discount applies when the full year is paid by 31 January. A 10% "
                    "discount applies to the third and each further child from the same family.")

    _section(d, "Payment plans and late payment",
             "If you cannot pay a term's fees in full, please contact the bursar before the due "
             "date to arrange a payment plan. Plans run for up to three months, are agreed in "
             "writing, and must be up to date before the next term starts.",
             "Fees more than 60 days overdue without an agreed plan are referred to the "
             "school's collections process. Reports are still issued to every learner.")

    _section(d, "Leaving the school",
             "A full term's written notice is required when a learner leaves the school. Notice "
             "must reach the office before the first day of the last term the learner attends; "
             "otherwise one term's fees are payable.")

    _section(d, "Transport",
             "The school bus runs three routes: Northcliff, Fairland and Cresta. Seats are booked "
             "per term with the office at least one week before the term starts.",
             "Learners must be at their stop five minutes early; the bus does not wait. If your "
             "child will not use the bus, tell the driver or the office before 06:30.",
             "Bus behaviour follows the school code of conduct; a learner may lose their seat "
             "after two written warnings.")

    _section(d, "Aftercare",
             "Aftercare runs from the end of the school day until 17:30 on all school days, "
             "including Fridays and early-closing days. It includes a snack and supervised "
             "homework time from 14:30 to 15:30.",
             "Aftercare is booked per term. Occasional days can be booked with the office by "
             "10:00 on the day.")

    _section(d, "Late collection",
             "Learners not in aftercare must be collected within 15 minutes of their finishing "
             "time. Learners not collected by then wait at the office and are booked into "
             "aftercare for that day; the occasional aftercare fee applies.",
             "Please phone the office if you are delayed.")

    _section(d, "Phones and devices",
             "Learners in Grade 5 to Grade 7 may bring a phone. Phones are switched off and "
             "handed in at the office at 07:40 and collected at home time. Phones are not "
             "allowed on camps or day outings. Smartwatches follow the same rule.",
             "A phone used during the school day is kept at the office until a parent collects it.")

    _section(d, "Homework, tests and reports",
             "Homework is set from Monday to Thursday: about 20 minutes for Grade 1–3 and about "
             "45 minutes for Grade 4–7. No homework is set over weekends or school holidays.",
             "Tests are announced at least five school days in advance. Report cards are issued "
             "at the end of each term on ClassUp, and parent–teacher meetings are held in the "
             "second week of Term 2 and Term 4.")

    _section(d, "Behaviour and anti-bullying",
             "Greenfield expects kindness, honesty and respect. Bullying in any form, including "
             "online, is never accepted. Learners and parents can report bullying to any teacher, "
             "the grade head, or confidentially through the office.",
             "Every report is investigated within five school days and the parents of the "
             "learners involved are informed.")

    _section(d, "Excursions, sport and extra-murals",
             "Day outings need a signed consent form returned at least three school days before. "
             "Learners without a form stay at school with supervised work.",
             "Extra-murals run from 14:30 to 15:30 (Grade 4–7) and include soccer, netball, "
             "chess, choir and coding club. Sign-up is in the first week of each term.")

    _section(d, "Photos and privacy",
             "We share class photos with parents on ClassUp only. Photos of learners are not "
             "published on social media without written consent. Parents may withdraw consent "
             "at any time by telling the office.",
             "The school processes personal information under POPIA. Parents can ask the office "
             "for a copy of the information we hold about their child.")

    _section(d, "Emergencies and closures",
             "If the school must close unexpectedly (for example severe weather or a water "
             "outage) we send an urgent announcement on ClassUp and WhatsApp before 06:30.",
             "During an emergency, learners stay at school under supervision until collected by "
             "a parent or an adult on the learner's collection list.")
    return d


def sports_day() -> Document:
    d = _doc(f"{SCHOOL} Sports Day Notice 2027",
             "Inter-house sports day is on Friday 26 February 2027 at the school field.")
    _section(d, "Sports day arrangements",
             "On sports day school closes at 11:30 instead of the normal Friday time. Aftercare "
             "runs as usual from 11:30.",
             "Learners wear their house T-shirt, green sports shorts, white trainers and the "
             "school hat, and bring a water bottle and sunscreen.",
             "Parents are welcome from 08:30. The tuck shop is open all morning; please bring "
             "your ClassUp tuck card.",
             "If it rains, sports day moves to Friday 5 March 2027.")
    return d


def main() -> None:
    for build, name in ((handbook, "Greenfield-Parent-Handbook-2027.docx"),
                        (sports_day, "Greenfield-Sports-Day-Notice-2027.docx")):
        path = HERE / name
        build().save(path)
        print(path)


if __name__ == "__main__":
    main()
