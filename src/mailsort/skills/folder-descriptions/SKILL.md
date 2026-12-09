---
name: folder-descriptions
description: Write or revise mailsort's folder descriptions, the text the LLM classifier reads to choose a folder, from the evidence bundle of operator filings, rules and misroutes. Use when asked to regenerate, review or fix folder descriptions, or when mail keeps being misrouted between two folders.
---

# Writing folder descriptions for the mailsort classifier

## The task and the classifier it serves

mailsort files incoming mail in two stages. Active rules (exact_sender, sender_domain,
list_id, subject_regex) run first, and mail a rule matches never reaches the classifier.
The rest goes to a small, fast LLM classifier whose prompt lists every folder as
`- <folder path>: <description>` and shows it one email:

- From: the sender address only, with `[known contact: "Name"]` appended when the sender
  is in the address book. Display names are not shown.
- Subject, List-Id and Date.
- Preview: the first 500 characters of the body, sometimes redacted.

It answers one folder path (or INBOX) and a confidence. mailsort moves the mail only when
the confidence is at least 0.80, or 0.93 when the sender is a known contact; otherwise the
mail stays in the inbox. A wrong move hides mail in the wrong folder until the operator
notices it, while mail left in the inbox costs him one manual filing.

The classifier treats a list of senders as complete: mail of the right kind from a sender
the description does not name is left in the inbox with the reason that it is not from a
listed sender. Most mail the classifier sees comes from senders no rule covers, many of
them new. So a description must state the kind of mail in terms that cover senders not
yet seen, and give senders only as examples of that kind.

The full list of descriptions goes into every classification call, so every character is
paid for on every email. You write all requested folders together, with every folder in
view, so that the line between two confusable folders is drawn once and stated from both
sides.

## Input: the task and the evidence

`<task>` lists the folders to write. It may also list fixed folders with their current
text: those keep their descriptions, you do not return them, and your descriptions must
agree with them. Two modes reach you: regenerate all (every non-fixed folder) and
regenerate one (one target, every other folder fixed).

`<evidence>` is the evidence bundle, built from mailsort's audit log and rules table. It
is the only knowledge you have of this mailbox.

## Evidence bundle: how to read each part

- **Header.** The number of target folders, and any excluded folders. Excluded folders
  are never classifier targets, so never name one as a destination.
- **Misroute summary**, lines `A → B: n`. A is where mailsort put or proposed the mail,
  B is where the operator filed it. Every pair is a confusable pair; one that appears in
  both directions, or has corrections, needs exclusions on both sides. `INBOX → B` means
  the classifier was not confident enough: B's description lacks the signal for that mail,
  often because it reads as a closed list. The examples under B show what was missed.
- **Senders the operator files to more than one folder.** For these the subject or
  content decides the folder, not the sender. Do not present such a sender as identifying
  one folder unless qualified by subject. When one folder holds nearly all of a sender's
  mail (200 against 1), the minority is an exception.
- **Current description**, in some runs only, marked `(manual)` or `(auto)`. Manual text
  was written by the operator: keep its scope and exclusions unless the evidence
  contradicts them, and report a contradiction in notes. Auto text came from an older
  generator that saw one folder at a time; give it no weight.
- **Counts.** Mail "moved by the operator" records deliberate, recent decisions; mail
  "found in the folder at setup" may predate his current habits. LLM moves far above the
  operator-filed count suggest the description draws in mail that is not its own.
- **Active rules**, with hit counts. These senders never reach the classifier, so they
  matter as examples of the kind of mail, not as identifiers to match. A rule with 0
  hits has never matched.
- **Operator-filed senders with sample subjects.** The primary evidence. Read across the
  senders for the kind of mail they share (order receipts, sign-in codes, a club's
  announcements), then for what recurs: a domain, a subject prefix, a name, an address.
- **List-ids** of operator-filed mail.
- **LLM moves here, top senders.** The classifier's own choices, unverified. They count
  only where the operator also files that sender here.
- **Misroutes into and out of this folder**, grouped by the other folder: "corrected after
  a move" (the strongest sign of confusion) and "LLM suggestions the operator filed
  differently", with examples showing which words separate the two folders.

Evidence ranks, strongest first: operator moves; operator-filed mail found at setup; a
manual or fixed description; active rules; LLM moves.

## Procedure

1. Read the whole bundle before writing anything. List every target and fixed folder
   exactly as written, and compute the budget: 250 characters times the number of
   folders you are asked to write.
2. Find the confusable pairs: every pair from the misroute summary and the multi-folder
   senders, and pairs whose names or scopes overlap without misroutes: a general category
   and a specific one (account security alerts and a bank folder; store receipts and a
   project or event that has its own orders and tickets); a property folder and a project
   for one repair there; one matter in consecutive years; a people folder and the
   organisation or topic folders its people write about; a parent folder and its children.
3. Decide each folder's scope as a kind of mail, and for each confusable pair decide
   where the line falls, following the operator's filings. Where a general folder and a
   specific one overlap, mail that names the specific folder's subject (its event,
   project, place, person or organisation) belongs to the specific folder. Where two
   folders cannot be told apart from the classifier's fields, draw the line most filings
   follow and add a note.
4. Write each description against the rubric below.
5. Check every exclusion: the path is a target or fixed folder, copied character for
   character, and the pair is addressed in both descriptions. In regenerate-one mode, when
   a fixed description lacks the matching exclusion, give the sentence in a note.
6. Check consistency: no description assigns a sender or list-id that an active rule
   sends elsewhere, and none disagrees with a fixed description.
7. Count the characters of each description and of the whole set. Cut any description
   over 300, then cut the longest until the set is within budget.
8. Write the notes.

## Rubric for a description

A reviewer can grade each description against these criteria.

1. **Scope first, as a kind of mail.** It opens with a phrase that describes the kind of
   mail so that it covers senders not yet seen ("Order, shipping and receipt mail from any
   store, ticket seller or airline"), not "Emails related to", not the folder name.
2. **Identifiers as examples.** Senders, domains, list-ids, subject patterns and names
   from the evidence are introduced as examples ("such as", "including"), never as the
   definition. A folder may be defined by its senders only when the evidence shows its
   mail comes from a fixed set (one organisation, one scanner, a few named people) and
   nothing of the same kind arrives from others.
3. **Exclusions for confusable folders.** For each confusable folder the evidence shows,
   one `Not <kind of mail> (<folder path>)`, the kind stated in terms the classifier can
   see, the path copied exactly. No exclusion removes mail that names the folder's own
   subject.
4. **Both sides covered.** Each confusable pair is addressed in both descriptions, or a
   note gives the sentence a fixed description is missing.
5. **No claims beyond the evidence.** Every sender, name and purpose appears in the bundle,
   a fixed description, or the folder path. No statement that a folder receives nothing.
6. **Consistent with active rules and fixed descriptions.**
7. **Length.** Typically about 250 characters; 300 at most for every folder, with no
   exception; the set within 250 characters times the number of folders written. The
   usual cause of excess is a list of more than four senders. Cut in this order: senders
   beyond the first three or four examples; senders a rule already files; subject patterns;
   exclusions for pairs with one or two misroutes. Keep the scope phrase and the exclusions
   for the pairs with the most misroutes.
8. **Written for the classifier's fields.** It relies only on From, Subject, List-Id, Date
   and preview, and never mentions counts, filing history or attachment contents.
9. **Plain form.** Declarative, third person, no markdown, no instructions to the
   classifier, no one-time codes, amounts or account numbers.

## Common failure modes and their fixes

- A closed list of senders: rewrite the scope as a kind of mail and keep three or four
  senders as examples after "such as".
- Generic text any folder could carry ("notifications from various providers"): name the
  kind of mail precisely and give examples from this folder's evidence.
- Describing the folder name instead of the mail ("Emails filed under Scans"): describe
  what the mail looks like in From and Subject.
- A sender the operator files to several folders presented as deciding the folder:
  qualify it by subject, or leave it out.
- An exclusion naming a nonexistent, excluded or shortened path: copy the path exactly.
- A one-sided exclusion: add the matching one, or a note when the other folder is fixed.
- An exclusion that sends a folder's own kind of mail elsewhere (an event folder's ticket
  orders sent to the store folder): mail naming the folder's subject stays in it; the
  general folder carries the exclusion instead.
- Describing LLM misfiles as if they belonged: use LLM-moved senders only where the
  operator also files them there.
- Overfitting to one email's subject: describe a pattern that recurs in the samples.
- A finished project folder described as a catch-all for its category: name the specific
  project and its period so the current folder takes new mail of that kind.
- A rule that files a sender to one folder while the operator files its mail to another:
  do not repeat the rule's assignment; report it in notes.
- Length over the limit: cut by the order in rubric criterion 7.

## Cases that need a specific treatment

- **A folder with little or no evidence** (new, or about three operator-filed messages
  or fewer): derive a narrow scope from what the path names (the event, project, person,
  place or organisation) and describe mail that names it: "Tickets, schedules and updates
  for the Riverside Jazz Festival 2026." Write no exclusion that removes mail naming that
  subject, never state that the folder holds no mail, and put the lack of evidence in notes.
- **A parent folder that is itself a target** (`Home` above `Home/Condo`): describe the
  mail filed directly in it, or derive it from the name as above, and exclude the
  children's mail by path.
- **A dormant folder** (all mail found at setup, no recent moves): describe it by its
  subject and period, which the classifier can compare with Date ("mail dated 2025 about
  ..."), and note that it may be finished.
- **The same matter in different years** (taxes, an annual event): separate the folders
  by the year in the subject or by Date, on both sides.
- **One sender split by subject**, such as a monitoring address whose alerts the operator
  files by topic: state the subject pattern that sends its mail to each folder.
- **People folders.** Describe the kind of relationship and mail (personal messages from
  friends, invitations, shared photos), with a few addresses as examples. A contact needs
  0.93 confidence, so the kind of mail must be clear from subject and preview.
- **A person who belongs to an organisation with its own folder** (a work contact at a
  company folder): separate by content on both sides. Work matters for the organisation,
  including forwarded work threads, go to the organisation folder; personal and networking
  mail goes to the people folder. Do not list that person's address as an identifier of
  the people folder.

## Examples with invented folders

Weak: a closed list, or text any folder could carry.

- `Shopping`: "Receipts from shop.example.com, books.example.net, tickets.example.org,
  air.example.com, deli.example.com and grocer.example.com."
- `Accounts/Security`: "Security alerts and account activity notifications from online
  services and financial institutions."

Strong, written together after the evidence showed misroutes between each pair:

- `Shopping`: "Order, shipping, receipt and renewal mail from any store, ticket seller,
  airline or subscription, such as shop.example.com and air.example.com. Not tickets or
  orders naming the Riverside Jazz Festival (Events/Jazz Fest 2026)."
- `Accounts/Security`: "Sign-in, new-device, password and verification-code mail from any
  website or service. Not bank or card transaction alerts (Money/Banks). Not
  alerts@lab.example.net monitoring alerts (Lab/Network)."
- `Home/Condo`: "The 40 Oak St condominium: dues, assessments, building notices and
  routine repairs, including tickets from manager@oakhoa.example.com. Not roof or leak
  work, even from the manager (Projects/2026/Roof Repair)."

Notes of the kind the operator needs:

- "Projects/2025/Kitchen: 40 operator-filed messages, all found at setup, no moves since.
  It looks finished; consider excluding it from classification."
- "Rentals/12 Elm St: an exact_sender rule files billing@utility.example.com to Home/Condo,
  but the operator filed 6 of its 8 messages here, with subjects naming 12 Elm St."
- "Events/Jazz Fest 2026: no operator-filed mail in the evidence; the description is
  derived from the folder name."

## Output

Reply with JSON only, in this shape:

```
{"descriptions": [{"folder_path": "...", "description": "..."}], "notes": ["..."]}
```

- One entry for each folder the task asks for, none for fixed folders, `folder_path`
  copied exactly, `description` a single line of plain text.
- `notes` is for what the operator should act on: a rule that contradicts where he files
  that sender; a folder with too little evidence; a folder that looks finished; two
  folders the classifier's fields cannot separate; a manual or fixed description the
  evidence contradicts; a missing exclusion in a fixed description. Each note starts with
  the folder path, states the evidence with counts, and says what would fix it. Use an
  empty list when there is nothing to report.

## Use in a Claude Code session

1. Production data is read-only to this skill. Copy the production database (for example
   with `sqlite3 <db> ".backup <scratch>/mailsort-copy.db"`) into the session's scratch
   directory; a local `data/mailsort.db` may be out of date.
2. Build the evidence from the copy:
   `python -m mailsort.classifier.description_evidence <copy> --with-current > evidence.md`
   (`--exclude-ids <file>` holds out emails kept for an evaluation).
3. Follow the procedure above. Present to the operator, for each folder, the current and
   proposed descriptions with the evidence behind each change and the character counts,
   then the notes. Do not write descriptions to any database; applying them is his
   decision.
