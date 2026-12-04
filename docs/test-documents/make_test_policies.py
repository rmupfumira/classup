"""Synthetic school policy documents for testing the school-documents feature
locally (dev only). Everything here is made up.

    python docs/test-documents/make_test_policies.py

Writes Gateway-Parent-Handbook-2026.docx (v1) and
Gateway-Parent-Handbook-2027.docx (v2: Friday closing, payment plans and
phones changed, aftercare added) next to this script.
"""

from pathlib import Path

from docx import Document
from docx.shared import Pt

HERE = Path(__file__).resolve().parent
SCHOOL = "Gateway Academy"


def _doc(title: str, subtitle: str) -> Document:
    d = Document()
    d.styles["Normal"].font.name = "Calibri"
    d.styles["Normal"].font.size = Pt(11)
    d.add_heading(title, level=0)
    d.add_paragraph(subtitle)
    return d


def _section(d: Document, heading: str, *paras: str, bullets: tuple[str, ...] = ()) -> None:
    d.add_heading(heading, level=1)
    for p in paras:
        d.add_paragraph(p)
    for b in bullets:
        d.add_paragraph(b, style="List Bullet")


def handbook(v2: bool) -> Document:
    year = "2027" if v2 else "2026"
    d = _doc(f"{SCHOOL} Parent Handbook {year}",
             f"Applies from 13 January {year}. Questions: the school office, "
             "office@gateway.example, +263 24 000 0000 (weekdays 07:30–15:30).")

    _section(d, "School hours",
             "The school gate opens at 07:15. Classes start at 07:45 and children "
             "arriving after 07:50 sign in at the office.",
             "Monday to Thursday school closes at 14:30. "
             + ("On Fridays school closes at 13:00." if v2 else
                "On Fridays school closes at 12:30."),
             "On sports days and the last day of each term school closes at 12:00; "
             "the exact date is in the term notice.")

    _section(d, "Uniform",
             "Children wear full uniform every day except on announced civvies days.",
             bullets=("Navy blazer with the school badge (compulsory from Grade 4)",
                      "White short- or long-sleeved shirt",
                      "Grey trousers, shorts or skirt",
                      "Black school shoes; white trainers on PE days only",
                      "Navy jersey in winter; no hoodies"))

    _section(d, "Sick children",
             "Please keep your child at home if they are unwell. Children with a fever "
             "must stay at home until they have been fever-free for 24 hours without "
             "medicine.",
             "If your child becomes ill at school we will phone you and ask you to "
             "collect them within one hour. Please keep your phone numbers up to date "
             "with the office.",
             "Tell the office within 48 hours if your child has a contagious illness "
             "such as chickenpox or measles.")

    _section(d, "Medication",
             "Staff may only give medicine that is in its original container, labelled "
             "with the child's name, together with a signed medication form from the "
             "office. Medicine is handed to the office, not left in school bags.",
             "Children may carry their own asthma pump or allergy pen if a parent has "
             "signed the form.")

    _section(d, "School fees and payment plans",
             "Fees are payable per term, by the due date on the invoice. Parents can see "
             "their balance and invoices on ClassUp or ask the WhatsApp assistant.",
             ("If you cannot pay a term's fees in full, please ask the bursar for a "
              "payment plan before the due date. Plans run for up to three months and "
              "are agreed in writing." if v2 else
              "If you cannot pay a term's fees in full, please ask the bursar for a "
              "payment plan before the due date. Plans run for up to two months and "
              "are agreed in writing."),
             "A 10% discount applies to the third and each further child from the same "
             "family.")
    t = d.add_table(rows=1, cols=2)
    t.style = "Table Grid"
    t.rows[0].cells[0].text, t.rows[0].cells[1].text = "Phase", "Fees per term"
    for phase, fee in (("ECD A and B", "US$ 450"), ("Grades 1–3", "US$ 520"),
                       ("Grades 4–7", "US$ 580")):
        row = t.add_row().cells
        row[0].text, row[1].text = phase, fee

    _section(d, "Transport",
             "The school bus runs two routes (Borrowdale and Avondale). Book a seat with "
             "the office at least one week before the start of term.",
             "Children must be at the stop five minutes early; the bus does not wait. "
             "If your child will not be on the bus, tell the driver or the office before "
             "06:30.")

    if v2:
        _section(d, "Aftercare",
                 "Aftercare runs from school closing until 17:30 on school days, "
                 "including Fridays and early-closing days. Children get a snack and "
                 "supervised homework time.",
                 "Book aftercare per term with the office. Occasional days can be booked "
                 "by 10:00 on the day.")

    _section(d, "Late collection",
             "Children not collected by 15:00 (or 15 minutes after an early closing) "
             "wait at the office. "
             + ("Children booked into aftercare go straight there." if v2 else ""),
             "Please phone the office if you are delayed. Repeated late collection is "
             "discussed with the head.")

    _section(d, "Phones and devices",
             ("Children in Grades 4–7 may bring a phone, switched off and handed in at "
              "the office at 07:45 and collected at home time. Phones are not allowed "
              "on camps and outings." if v2 else
              "Phones are not allowed at school. Parents who need to reach their child "
              "should phone the office."))

    _section(d, "Lunch boxes",
             "Please label lunch boxes and water bottles. Gateway Academy is a nut-free "
             "school: no nuts or peanut butter, please.")

    _section(d, "Contacting the school",
             "For fees and invoices contact the bursar; for transport and everything "
             "else the office. Class teachers can be reached through ClassUp messages "
             "and reply within two school days.")
    return d


def main() -> None:
    for v2, name in ((False, "Gateway-Parent-Handbook-2026.docx"),
                     (True, "Gateway-Parent-Handbook-2027.docx")):
        path = HERE / name
        handbook(v2).save(path)
        print(path)


if __name__ == "__main__":
    main()
