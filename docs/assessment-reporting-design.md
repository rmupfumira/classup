# Assessment, marks and academic reporting — assessment and design

Status: **approved 2026-12-11** (owner decisions D1–D4 in §11; D5–D7 as
proposed). Reference document: a Zimbabwean junior-school Grade 4 term
report (Washington Hill Junior School, Term 3 2026), described in §1.4.

---

## 1. What exists today

### 1.1 Two mark stores and a one-way copy

| Store | Where | Written by | Read by |
|---|---|---|---|
| Exam results | `exams` → `exam_subjects` (one row **per paper**) → `exam_results` (one row per paper × learner) | mark-entry page `/exams/{id}/papers/{es}/mark` (`exam_service.save_results`) | exam pages only |
| Report-card JSON | `daily_reports.report_data.sections[<academic section>][subject_id] = {marks_obtained, remarks, papers?}` | report create/edit form (one author, whole document) **or** `exam_service.finalize_exam` | report card web view, PDF, email, WhatsApp bot, MIS (positions, merit lists) |

`finalize_exam` copies exam marks into **draft** report cards (weighted mean of
papers, rescaled to the template's subject total, `remarks: ""`). Nothing
flows back; reopening an exam leaves the copies; saving the report edit page
drops the `papers` breakdown (`reports/edit.html collectFormData`). The report
date is hard-coded to the 28th of Mar/Jun/Sep/Nov.

### 1.2 What is sound and is kept

- **Multi-paper exams**: `ExamSubject` already is "a paper" (`paper_name`,
  `total_marks`, `weight_percent`, `pass_mark`, scheduling, invigilator),
  several per subject, curriculum paper templates (`exam_paper_templates`).
- **Rosters by year** (`year_end_service.roster_ids`, `student_enrollments`) —
  the class *as it was* that year, not today's class.
- **Subject teacher assignments exist**: `class_subject_teachers`
  (class, subject, teacher) and `access_scope.subject_teacher_pairs`; exams
  already scope papers to them. **Class teacher** = `teacher_classes` (one per
  class since 2026-10-27).
- **Grading systems** with bands `{min, max, grade, description, points}`;
  curriculum packs (ZIMSEC etc.) already define `points` (= Zimbabwean units).
- **Pure card maths** in `report_summary.py` (well tested), the term label rule
  (`report_terms.py`), the trend (`report_trends.py`), WeasyPrint PDFs,
  `finance_audit`-style audit pattern, the one calendar resolver
  (`academic_calendar`), the billing balance function (`_balances_for`).

### 1.3 Weaknesses (each blocks the brief)

1. **Ownership.** A report card is one JSON document any class teacher can
   overwrite wholesale (`PUT` replaces `report_data`) and finalise straight to
   parents. Subject teachers cannot open it; per-subject comments have no
   author; class-teacher / head comments are generic NARRATIVE fields;
   signatures are blank lines.
2. **Class teacher can mark every paper** of their class even when subject
   teachers are assigned (`_scope_papers_to_teacher`: TeacherClass OR pair).
   Subject-teacher mode is a per-school switch, default **off**.
   `academic_service.can_teacher_grade_subject` (the intended central rule) is
   never called.
3. **No lifecycle.** Exams: DRAFT…FINALIZED, `COMPLETED` unused, no per-subject
   submission, `reopen_exam` unchecked. Reports: DRAFT → FINALIZED only; no
   review, approval, amendment, version or audit of edits.
4. **No positions.** Card "rank" is a typed number. Computed ranks exist only in
   MIS, over report-card JSON, unweighted, by *current* class. No grade
   position. Exams are per class — nothing groups a grade's exams, so a grade
   position cannot be computed.
5. **Six grade-band implementations** that disagree on values in a band gap
   (`GradingSystem.get_grade_letter`, `mis_service.classify_percentage` — gap →
   *lowest* band, `report_summary`, `report_pdf._grade_for`, two JS copies).
   Three percentage calculations in `exam_service` alone. The PDF ignores
   per-subject scales, papers, totals and attendance.
6. **Data integrity.** `save_results` does not check the learner is on the
   exam roster; weights are only kept at 100 by `add_paper`; a missing paper is
   silently left out of the weight (inflates the subject %); no exempt flag;
   `Exam.academic_year` String vs enrolment year Integer vs term JSON ids vs
   `Exam.term` int.
7. **Missing data:** no admission number; no "units"; attendance stored in
   `_term_summary` but never rendered; fees never on a card.
8. **No head-teacher concept**: four fixed roles; "Headmaster" exists only as
   terminology (`tenant.py` country terms). No campuses (on hold).

### 1.4 The reference report card (conventions to support natively)

- Header: name, surname, class, term, year, **term ending** date, **class
  position** + **number of learners in class**, **grade position** + **number
  in grade** (left blank on the sample — must be optional).
- Per learning area: **papers** with possible and obtained marks (English 60+40,
  Indigenous Language 40+60, others 50+50); one **%** per subject = obtained ÷
  possible over its papers; **units** (grade points, 1 = best); **one teacher's
  comment per subject**. Some subjects print a make-up line ("Agriculture 50%,
  Science & Technology 30%, ICT 20%") — curriculum description, *not* mark
  weights.
- **Grand total**: possible 600 (6 × 100), obtained 547 = sum of subject %s,
  total units 6, outcome word **Pass**.
- Sport, hobbies; **class teacher's remarks**, signature, date; **head / deputy
  head's comments**, signature; school stamp; **fees owing**, **next term
  fees**.
- The sample itself contains an arithmetic error (Indigenous Language 27 + 54 =
  81, written 87; the grand total only works with 87). ClassUp must compute
  every total — teachers enter paper marks only.

---

## 2. Domain model (target)

```
GradeLevel 1─* SchoolClass 1─* Student (class_id; enrolment rows by year)
SchoolClass 1─1 class teacher      (teacher_classes, unchanged)
SchoolClass *─* Subject            (class_subjects, unchanged)
(class, subject) *─* teacher       (class_subject_teachers = SUBJECT TEACHER, always on)
staff_responsibilities             (HEAD | DEPUTY_HEAD, school scope; campus later)

AssessmentSeries  (year, term, name, grade levels)   NEW — "End of Term 3 2026"
  1─* Exam (one per class, existing)                  + series_id
        1─* ExamSubject = paper (existing)            + component kind
              1─* ExamResult (existing)               + status ENTERED|ABSENT|EXEMPT
  subject structure per (series, grade, subject)      NEW — papers + aggregation rule
  SubjectSubmission (exam, subject)                   NEW — DRAFT→SUBMITTED→ACCEPTED|RETURNED
  SubjectComment (series, learner, subject)           NEW — author = subject teacher
  ReportCard (series, learner)                        NEW — lifecycle, remarks, head comment,
                                                       extras, published snapshot + versions
```

**Single source of truth for marks: `exam_results`.** The report card's
results are *computed* from them; they are never typed into report JSON again.
Daily / progress reports (`daily_reports`) stay exactly as they are.

---

## 3. Teacher responsibilities and enforcement

| Responsibility | Comes from | May | May not |
|---|---|---|---|
| Subject teacher | a `class_subject_teachers` row (class, subject) | enter / edit marks for that subject's papers of that class while the subject is DRAFT or RETURNED; write that subject's comment per learner; submit; see own subject stats | touch another class's or subject's marks; edit after submission |
| Class teacher | `teacher_classes` | see every subject's results + comments for the class; see submission status; flag a subject back to its teacher ("return with a note"); write the class-teacher remark + extras (sport, hobbies, conduct); submit the class's cards to the head | change any mark or subject comment |
| Head / deputy head | `staff_responsibilities` (new; any staff user) | see all classes; add head comment; approve, return to class teacher, publish; approve a publication exception | change marks (only via amendment, §6.3) |
| School admin | role SCHOOL_ADMIN | configure series, structures, ranking, report layout; assign teachers; act as head **if decision D2 says so** | — |

- One user may hold several responsibilities; each action is authorised by the
  responsibility it needs (a class teacher who also teaches Maths enters Maths
  marks *as the Maths teacher*).
- **Enforcement in one place**: new `app/services/assessment_access.py`
  (`can_mark(user, exam_subject)`, `can_comment_subject`, `is_class_teacher`,
  `is_head`), called by every service write path; API and web only translate
  errors. Replaces `_scope_papers_to_teacher`'s "class teacher OR pair" rule and
  the never-called `can_teacher_grade_subject`.
- **Primary schools** (one teacher teaches everything): "Assign the class
  teacher to all subjects" on the class page creates the pairs in one click.
- **Backward compatibility — computed, not backfilled** (as built, phase 2):
  instead of copying the class teacher into `class_subject_teachers` for
  every unowned subject, `assessment_access.marking_condition` computes it:
  - school setting **Subject teachers off** (primary pattern): the class
    teacher marks every subject (assignments are ignored, as before);
  - **on**: the assigned teachers mark their subject; the class teacher marks
    only subjects no *active* teacher is assigned to.
  Same result as the backfill, but it never drifts when a subject is added,
  a class teacher changes or a subject teacher leaves. Primary schools need
  no "assign all" step. Admins mark everything at their own school.

---

## 4. Assessment structure and calculation

### 4.1 Series and structure

- **AssessmentSeries** (new): `academic_year` (int), `term_number`, `term_id`
  (from `academic_calendar`), name, kind (END_OF_TERM | MID_TERM | CONTINUOUS),
  `grade_level_ids[]`, `counts_for_report` (bool), status, dates (marks open,
  submission deadline, term ending date printed on the card). Creating a series
  creates the per-class `exams` (existing) for every class of those grades.
- **Subject structure** per (series, grade level, subject): a list of
  components `{name, kind PAPER|PRACTICAL|COURSEWORK|CA, possible_marks,
  weight}` + `aggregation` + optional make-up line for the card. Seeded from the
  curriculum paper templates and the previous series of the same grade (copy
  forward); edits allowed until the first mark is entered. Each class exam's
  `exam_subjects` are materialised from it (existing rows = papers).

### 4.1a Schools that don't use the exam module (owner 2026-12-11)

Term reporting must not depend on the exam module (`exam_management`). The
series + subject structure + results tables are the reporting backbone and
work with the exam module switched off:

- A series can be a plain **"Term 3 report"**: per subject one component
  ("Mark", out of the subject's total) unless the school sets papers.
  The per-class result containers are created internally (the same tables the
  exam module uses); exam-only features (scheduling, rooms, invigilators, exam
  pages) appear only when the exam module is on.
- **Direct entry on the report**: the learner's report screen lists every
  subject; the subject teacher edits the rows of the subjects they are assigned
  (marks per component + comment), the rest is read-only. A class teacher who
  teaches everything (primary) fills the whole card. These edits write the same
  results rows as the class mark sheet — two screens, one store — so totals,
  units, positions, submission and approval behave identically.
- Legacy template report cards with hand-typed marks remain available (D7).

### 4.2 Aggregation (pure, one module: `app/services/assessment_maths.py`)

Distinguishes **raw** marks (entered), **weighted** marks, **subject
aggregate** and **final %**:

- `SUM` (Zimbabwean default): subject % = Σ obtained ÷ Σ possible × 100 — a
  paper's possible marks *are* its weight (English 54/60 + 32/40 = 86 %).
- `WEIGHTED`: subject % = Σ (obtained_i ÷ possible_i × w_i) ÷ Σ w_i, weights
  must total 100 (enforced on save of the structure).
- Rounding rule per school: subject % to 0 or 1 dp, half-up (Decimal, never
  float); grade from the rounded subject %; overall from unrounded aggregates
  then rounded (as `report_summary` does today).
- **Missing / absent / exempt** per paper:
  - EXEMPT: the paper (or whole subject) is removed from both numerator and
    denominator; an exempt subject is listed as "Exempt", excluded from totals
    and ranking.
  - ABSENT: policy `absent_counts_as` = ZERO (default) | INCOMPLETE.
  - Missing (no row yet): the subject is **incomplete** — never silently
    re-weighted (today's behaviour is fixed).
- **Units**: the grading band's `points` for the subject %; total units = Σ.
- **Grand total** per school setting: `SUM_OF_PERCENTAGES` (the sample: 600 /
  547) or `SUM_OF_RAW` (Σ obtained / Σ possible across all papers).
- **Outcome** ("Pass"/"Fail"/custom words) by a configurable rule: minimum
  overall %, and/or maximum total units, and/or minimum subjects passed, and/or
  required subjects passed (e.g. English + Maths). No hardcoded threshold.
- **One grade-band rule** replaces the six: inclusive bands; a value in a gap
  takes the band below (current `report_summary` rule). `mis_service`,
  `report_pdf`, exams JS and `GradingSystem.get_grade_letter` all delegate.

---

## 5. Ranking

Computed by `assessment_maths.rank(entries, policy)` — pure, deterministic,
unit-tested — at **class-review submission (provisional, staff only)** and
**publication (final)**, from accepted results only.

Policy (`tenant.settings.academics.ranking`, per school; optionally overridden
per grade):

| Setting | Options (default first) |
|---|---|
| class positions | on / off |
| grade positions | off / on |
| basis | overall % · grand total marks · total units (lower is better, tie-break overall %) |
| subjects | all reported subjects · compulsory only · chosen list · best N |
| subject weighting | equal · per-subject weights |
| ties | standard competition (1, 1, 3) · dense (1, 1, 2) · modified competition (1, 2, 2, 4) |
| incomplete learners | not ranked ("—") · ranked last · missing counted as 0 |
| absent from all papers | not ranked · ranked |
| exempt subjects | removed from the learner's basis (default) |
| show on card / to parents | yes · staff only |

- **Population**: class = learners on the exam's roster (year roster, not
  today's class); grade = union of the series' class rosters for that grade.
  "Number of learners in class / grade" = learners *ranked* (policy decides if
  unranked learners count; default: everyone on the roster).
- **Reproducible and auditable**: the published card stores the policy version,
  the basis value, the position, the population size and a ranking run id;
  `ranking_runs` keeps inputs' hash + results so a position can be explained
  and recomputed. Positions are never recomputed silently after publication
  (amendments recompute explicitly, §6.3).
- Fixes MIS: merit lists read the same published results.

---

## 6. Report card, lifecycle and amendments

### 6.1 Composition (`report_cards`, one per learner × series)

Computed live until publication, frozen in `published_snapshot` at publication:
learner (name, **admission number** — new `students.admission_number`), class,
grade, year, term, term ending date, positions + populations; per subject: name,
make-up line, components (possible / obtained / absent / exempt), %, grade,
units, **subject comment + author**; grand totals, units, outcome; attendance
(from the attendance register for the term dates — existing service); extras
(sport, hobbies, conduct — school-configured fields); class teacher remark
(+ who, when); head comment (+ who, when); fees owing and next term fees
**only** when the school's report policy turns them on (balance from
`billing_service._balances_for` at publication; next-term fees from the fee
engine's expected charges for the learner).

### 6.2 Lifecycle

```
Subject level (per class × subject):  DRAFT → SUBMITTED → ACCEPTED
                                            ↘ RETURNED (class teacher / head, with note) → DRAFT
Card level (per learner):  IN_PROGRESS → CLASS_SUBMITTED → APPROVED → PUBLISHED
                                       ↖ RETURNED (head → class teacher, with note)
```

- Subject submission requires every roster learner to have a status per paper
  (mark, absent or exempt); a comment per learner is required or optional
  (school setting). Submission locks the subject's marks.
- Acceptance: automatic on submission (default) or by the class teacher
  (school setting "class teacher accepts subjects").
- Class teacher may submit cards only when every subject is ACCEPTED and every
  remark is written — or with an explicit **exception** (head / admin, reason
  recorded) for a learner or subject.
- Head approves (per learner or whole class), writes the head comment (bulk
  "same comment for selected" allowed), publishes. Publication: positions
  final, snapshot frozen, PDF, parents notified (existing report-ready email /
  WhatsApp / in-app), webhook `report.finalized` kept.
- Completeness checks (`report_readiness(series, class)`) drive the dashboards
  and every gate: missing papers, missing marks per learner, missing subject
  comments, subjects not submitted, missing class remarks, not approved.

### 6.3 Amendments after publication

A head or admin opens an amendment with a reason → the affected subject
returns to its teacher (or the head edits the comment) → re-approval →
republication creates **version n+1** of the card snapshot; the previous
version is kept; positions are recomputed for the class/grade and every card
whose position changed is re-versioned; parents get one "updated report"
notice. Every change of a mark after submission writes an audit row
(`academics.marks.*`, before/after, like `finance_audit`).

### 6.4 Existing report cards

`daily_reports` REPORT_CARD rows stay readable (parent list, PDF, trend,
WhatsApp) — history is untouched. New series produce `report_cards`; the
parent reports list shows both, newest first. `exam_service.finalize_exam`'s
copy into `daily_reports` is retired for schools that use series (kept for
exams outside a series until a later release).

---

## 7. User experience

- **Subject teacher → "My marking"**: year + term → list of my (class,
  subject) pairs with status chips (Not started / 12 of 31 / Submitted /
  Returned). Mark sheet: learners × papers grid, keyboard navigation
  (Enter/Tab down, arrows), A = absent, E = exempt, live subject % and grade,
  comment column with quick-phrase suggestions, autosave per cell with a saved
  indicator, validation (≤ possible, numeric), "Submit subject" with a
  readiness check. Paste a column from a spreadsheet.
- **Class teacher → "Class reports"**: subject × status board (who has
  submitted, missing counts), learner list with results preview, remark editor
  (next / previous learner), extras, positions preview (provisional), "Return
  subject to teacher", "Submit to head".
- **Head → "Report approval"**: progress by grade and class (subjects
  submitted, cards ready, approved, published), drill-down, approve / return /
  comment / publish, exceptions.
- **Admin → Settings → Assessment**: series, subject structures, ranking
  policy, outcome rule, rounding, report layout (which blocks show: positions,
  units, attendance, sport/hobbies, fees, stamp image, signature images),
  head assignment.
- **Report card PDF**: the reference card's information order, modern layout,
  school branding, one A4 page for up to ~12 subjects, digital sign-off lines
  ("Approved by … on …") + optional uploaded signature / stamp images.

---

## 8. Database and API changes (one migration per phase, RLS on every new table)

New tables: `assessment_series`, `subject_structures`, `subject_submissions`,
`subject_comments`, `report_cards`, `report_card_versions`, `ranking_runs`,
`staff_responsibilities`. New columns: `exams.series_id`,
`exam_subjects.component_kind`, `exam_results.status` (+ backfill from
`is_absent`), `students.admission_number` (unique per school among live rows).
No assignment backfill (computed, §3).

API (all `/api/v1`, every write authorised in `assessment_access`):
`/assessment-series…` (CRUD, structures, open/close), `/marking/my-assignments`,
`/marking/{exam_subject}/results` (GET/PUT cells), `/marking/{exam}/{subject}/submit`,
`/marking/{exam}/{subject}/return`, `/subject-comments…`, `/class-reports/{series}/{class}`
(board, remarks, extras, submit), `/report-approval/{series}` (progress, approve,
return, publish, exceptions), `/report-cards/{id}` (+ `/pdf`, `/versions`,
`/amend`), `/settings/assessment` (ranking, outcome, layout), `/staff-responsibilities`.

---

## 9. Migration and backward compatibility

- No existing table is dropped or rewritten; legacy report cards and exams keep
  working. Existing exams can be attached to a series later.
- The computed marking rule (§3) keeps every current marker able to mark,
  except a class teacher on a subject another active teacher is assigned to
  in a school with subject teachers on (D3, intended).
- Grade-band unification changes one visible behaviour: MIS classified a value
  in a band gap into the **lowest** band; it will take the band below (as the
  report card already does). Listed in the release note.
- Parent trend (`report_trends`) keeps reading legacy cards and adds published
  `report_cards`; it still never shows positions (positions appear only on the
  card itself, and only if the school publishes them).

---

## 10. Phased plan (each: migration if any, tests green, docs, staging)

| Phase | Deliverable |
|---|---|
| 1 | This document + decisions |
| 2 ✅ | `assessment_access` (computed marking rule, §3) + `staff_responsibilities` (Settings → General → School leadership, `/api/v1/staff-responsibilities`) + `students.admission_number`; exam papers split *see* (class teacher sees all) from *mark*; migration `20261211_000201`; tests `test_assessment_access.py` |
| 3 ✅ | `assessment_maths` (Decimal: aggregation SUM / WEIGHTED, ENTERED / ABSENT / EXEMPT / missing, half-up rounding, units, grand total, outcome rule, one grade-band rule) — `report_summary`, `mis_service.classify_percentage`, `GradingSystem.get_grade_for_percentage`, `report_pdf`, the report-ready email and `ClassUp.gradeFor` (mark sheet, report form) all use it; `exam_results.status` (migration `20261211_000301`, backfilled); mark sheet Sat / Absent / Exempt; roster check on save; finalisation never re-weights a missing paper (absent = 0 or incomplete by `settings.academics.absent_counts_as`); two papers' weights stay at 100 together; tests `test_assessment_maths.py` (incl. the reference card: its marks add to 541, not the 547 written), `test_exam_phase3.py` |
| 4 ✅ | `assessment_series` + `subject_structures` (seeded: copy forward → curriculum papers → one paper; locked once marked) + materialised class exams (`exams.series_id`, existing exams attached) + `subject_submissions` (submit / return with reason / accept by class teacher, head or admin; notifications) + `subject_comments`; pages `/assessment/series`, `/marking`, keyboard mark sheet (A / E, Enter down, autosave, column paste); migration `20261211_000401`; tests `test_assessment_phase4.py` |
| 5 ✅ | `assessment_maths.rank` / `ranking_entry` (pure: ties 1,1,3 · 1,1,2 · 1,2,2,4; basis overall % / grand total / units; all / compulsory / best N; incomplete not ranked / last / zero; absent from all) + `assessment_policy` (`settings.academics`, page `/assessment/settings`; D1 ZW class positions on; D4 fees on; D5 accept on submit by default; comments-required rule) + `assessment_results` (one calculation for positions and cards) + `ranking_runs` (migration `20261211_000501`; provisional = entered marks, final = accepted subjects; inputs hash) + positions page; tests `test_assessment_phase5.py` |
| 6 ✅ | `report_cards` + `report_card_versions` (migration `20261211_000601`), `report_card_service` (compose from `assessment_results` + positions + term attendance + fees; class-teacher board `/class-reports`, remarks + extras, submit gate = all subjects ACCEPTED + remark or a head exception; head `/report-approval` approve / return / comment / publish), publication = FINAL positions + frozen snapshot + version row + in-app notice, then `report_card_published` job (email + PDF, WhatsApp, `report.finalized` webhook); card page + PDF (fees on the parent copy only); parent "Term reports" list; tests `test_assessment_phase6.py` |
| 7 ✅ | Amendments (`report_card_service.amend`, migration `20261211_000701`: reason / by / at; optional subject reopened to its teacher; parents keep the published copy) → republication as version n+1 + positions-only re-versions of other cards + "Updated report" notices; `academics_audit` (`academics.marks.update` after submission, `academics.report_cards.amend` / `publish`); head progress with marks missing / ready / amending; MIS merit lists + rollups over published term cards; series exams no longer copied into `daily_reports` (§6.4); tests `test_assessment_phase7.py` |
| 8 | Real-world scenario tests (the reference card reproduced end to end; a 3-class Form 3 with subject teachers; ties; absences; exemptions; amendments), hardening, docs |

---

## 11. Owner decisions (2026-12-11)

Also: term reports work without the exam module, with marks typed directly on
the report (§4.1a).

Answered: **D1** per-school setting (as proposed); **D2** head responsibility
+ admins may act as head; **D3** class teachers mark only assigned subjects
(with the backfill); **D4** fees owing / next term fees **on by default** (a
school can switch them off; still parent-facing card and PDF only, teachers
never see fees). D5–D7: as proposed below.

- **D1 — Positions on cards vs the earlier "never show rank" rule** (parent
  trend). Proposal: positions are a per-school setting, default **on for class,
  off for grade** for Zimbabwean schools, off elsewhere; the trend keeps never
  showing them.
- **D2 — Who is the head?** Proposal: a "Head / Deputy head" responsibility any
  staff user can hold (set by admins); school admins can always act as head as
  well (small schools where the admin is the head).
- **D3 — Class teacher marking.** Proposal in §3: class teachers mark only
  subjects they are assigned to; the migration assigns them every subject that
  has no other teacher, so nothing breaks; primary schools get "assign all".
- **D4 — Fees on report cards.** Proposal: off by default; a school turns on
  "fees owing" and/or "next term fees" in the report layout; shown only on the
  parent-facing card and PDF, never to teachers.
- **D5 — Acceptance of submitted subjects**: automatic on submission (default)
  or by the class teacher (setting).
- **D6 — Campuses** stay on hold (owner 2026-12-11); every new table carries
  `tenant_id` and the access module has one place to add a campus scope later.
- **D7 — New series vs legacy report-card templates**: new term reports go
  through series; the old template-based REPORT_CARD stays for schools not
  using series (no forced migration). Template-based daily / progress reports
  unchanged.
