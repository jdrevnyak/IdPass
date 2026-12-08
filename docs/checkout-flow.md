# Checkout flow

A reader in a classroom records when a student leaves the room and prints the slip they carry. Checkout is starting an **outing**: Bathroom, Nurse, Water, or Guidance. Coming back is ending that outing. A **pass out** is a separate printed permission and is not an outing.

Terms used here are defined in `GLOSSARY.md`.

## What the app is

Two surfaces share one record of students and outings.

| Surface | Who uses it | What it does |
| --- | --- | --- |
| Classroom reader | Students and teachers, on a touchscreen kiosk with an NFC reader and a receipt printer | Starts and ends outings, keeps the bathroom line, prints hall passes, and lets a teacher log in or out of this classroom |
| Web app | A signed-in adult | Dashboard of who is out, student list, analytics, attendance, and settings |

The reader is online-first. While the network is up, writes go to the shared database and other readers for the same classroom see them. If the network is down, the reader keeps working on a local copy and sends those records up when the connection returns. The bathroom line lives only on that reader, and only while the reader stays on the same classroom.

The home screen is four destination tiles — Bathroom, Nurse, Water, Guidance — plus a status line, a “students out” pill, the classroom name, the clock and current period, the logged-in teacher when someone is logged in, a Wi-Fi mark, and a settings gear. When nobody is logged in, the tiles are hidden and the card shows “Teacher log in.”

## How a person is recognized

A card tap is read before anything else on the screen, except while a modal dialog or the settings PIN pad is open.

1. If the card is a **teacher card**, and it is between the first bell and the end of the last period (including passing), it logs that teacher in when nobody is logged in. The teacher menu stays closed. If someone is already logged in, the same tap opens the teacher menu. The teacher card wins even when that same card is also linked to a student. The reader keeps reporting a badge that stays on it. Those reports are the same tap, so logging in does not open the teacher menu. A later tap, after the badge has left the reader, opens the menu when someone is already logged in. Before the first bell and after the last period the tap is refused.
2. If the card belongs to a student, the reader presents that student.
3. If the card is unknown and some students have no card yet, the reader offers to link it. After a link, the student taps again to start an outing.
4. If the card is unknown and every student already has a card, the reader says so and stops.

A student can also type an ID. Tapping the status line opens a keypad. The same present-student path runs once the ID matches.

While a destination keypad is already open, a student card completes that destination instead of opening the picker. A teacher card closes that screen. If nobody is logged in, the tap logs that teacher in. If someone is already logged in, it opens the teacher menu when the school-day window allows it.

## Starting an outing

This is checkout.

**From a card or a typed ID.** The reader looks up the student, then:

- If they are at the front of the bathroom line and the bathroom is free, it starts their bathroom outing immediately. During the restricted window it refuses and leaves them in line.
- If they are already waiting in the bathroom line, it shows their place (“You are 2nd in the bathroom line”) and a Leave button.
- Otherwise it asks “Where are you going?” with Bathroom, Nurse, Water, and Guidance. The picker closes on its own after 10 seconds if nobody chooses.

**From a destination tile.** Tapping Bathroom, Nurse, Water, or Guidance opens that destination’s keypad. The student taps their card or types an ID and confirms. If that kind of outing is already active in the classroom, the keypad offers to end a visit instead of creating a pass.

A successful start records the outing for this classroom, shows a short confirmation, and prints a hall pass: student name, student ID, the classroom as the location, and the time. The slip types are `BATHROOM PASS`, `NURSE PASS`, `WATER PASS`, and `GUIDANCE PASS`. Printing happens off the main thread so a slow printer does not freeze the kiosk. A failed print is reported; the outing still stands.

The same student tapping or submitting the same destination again within 4 seconds is ignored, so one card read cannot start and end an outing.

Students can start an outing only while a teacher is logged in and a scheduled period is running. During passing, and before the first bell or after the last period, a student cannot start an outing or join the bathroom line. Logging out ends every active outing in this classroom.

### One outing at a time for this student

If the student already has an outing, the picker hides the other destinations and offers only the button that ends the one they are on. Bathroom is checked first, then Nurse, Water, Guidance.

Starting a bathroom outing is refused while that student is on a Nurse, Water, or Guidance outing. The message is “End your other visit before using the bathroom.”

### Bathroom is one student at a time

Only one bathroom outing can be open in this classroom. Nurse, Water, and Guidance do not have that lock: more than one student can be on those at once, including while someone else is in the bathroom.

If the bathroom is busy, or anyone is already waiting, the Bathroom choice reads **Join line** instead of starting an outing. A place in line is not an outing and does not print a hall pass.

The student can start the bathroom outing only when both are true:

- nobody is on a bathroom outing, and
- the line is empty, or they are at the front.

When they start, they leave the line and the next student becomes the front.

### The bathroom line

The line is ordered. Joining appends the student. Joining again does not move them; it shows the place they already have.

The front student gets **120 seconds** once the bathroom is free. The clock runs only while the bathroom is free and the restricted window is not in effect. During the restricted window the clock pauses and keeps the time already used. If the front student does not start before the 120 seconds are up, only that student is removed and the next student’s turn begins.

The home status line prefers the front student’s countdown (`Name  1:42  ·  3 waiting`) over the “who is out” line. A **Leave** button appears beside that countdown and removes the student at the front. The place screen’s Leave button removes that student, wherever they stand.

Starting a Nurse, Water, or Guidance outing removes the student from the bathroom line.

The line is cleared when the classroom id changes and when a passing period begins.

### When the bathroom is closed

During the first 10 minutes and the last 10 minutes of the current scheduled period, a student cannot start a bathroom outing and cannot join the line. Someone already in line can still see their place. Outside a scheduled period this window does not apply.

The reader’s LED is red when the bathroom is restricted, during passing time, or while any student is on any outing. It is green when a bathroom outing is allowed.

While a bathroom outing is active, or while anyone is waiting, the Bathroom tile stays tappable and reads **Join line**. Nurse, Water, and Guidance tiles flip to an “end” label while an outing of that type is active.

## Coming back

Ending an outing is the same gesture as starting one.

- The picker shows only “End …” for the outing this student is on.
- Or they open that destination’s keypad and tap their card or enter their ID.

The reader stamps the end time, stores the duration in minutes, and does not print another slip. The confirmation stays up for a few seconds, then the keypad closes.

The teacher can end every active outing in this classroom from the teacher menu. The menu lists who is out and asks for confirmation. The bathroom line is left as it is.

## When an outing ends on its own

Two clocks close outings without a return tap.

- **Passing time.** Once per passing window, every bathroom outing is ended and the bathroom line is cleared. Nurse, Water, and Guidance are not ended by passing time.
- **Period end.** Each outing is closed when the clock passes the end of the period that contained its start. The recorded end time is that period’s end, not the moment the reader noticed. This applies to Bathroom, Nurse, Water, and Guidance.

## Teachers and the school day

A teacher card is enrolled once, with that teacher’s name, and every reader recognizes it. Clearing the card or changing the name on any reader updates all of them.

From the first bell through the end of the last period, including passing, a teacher-card tap logs that teacher in when nobody is logged in, on any reader, and does not open the teacher menu. Once someone is logged in, the same tap opens the teacher menu. Before the first bell and after the last period the tap is refused.

### Log in and log out

A teacher-card tap while nobody is logged in is log in. Log in makes that teacher the **logged-in teacher** for this classroom and replaces whoever was logged in. Log out leaves nobody and ends every active outing in this classroom. The bell does not log anyone out. Logging in on another classroom’s reader leaves this room as it is. Every reader with the same classroom id shows the same person. A new school day starts with nobody logged in.

A pass out does not log anyone in.

If two readers disagree, including while offline, the later log in or log out wins.

### Period record

When a period ends, including homeroom, one **period record** is saved: the date, the classroom, the period, and the last teacher who was logged in at any moment during that period, or unclaimed. The name is copied onto the row, so a later rename does not rewrite it. A login during passing does not change the period that already ended. A teacher who logs in during the gap before a period and is still logged in after that period starts counts for that period. Logging out a minute before the bell still leaves them on that period’s row. The row is kept in the shared database. No screen browses it on the reader or in the web app.

## Teacher menu

Once a teacher is logged in, a teacher-card tap opens the teacher menu. It shows the teacher who tapped, how many students are out, how many are waiting, and these actions:

| Action | What it does |
| --- | --- |
| End active outings | Ends every open outing in this classroom after confirmation |
| Pass Out | Prints a pass out. Nothing is recorded as an outing |
| Reprint last pass | Prints the last hall pass from this reader session again |
| Bathroom line | Lists who is waiting. The teacher can remove one student or clear the line |
| Log in | Makes the teacher who tapped the logged-in teacher for this classroom |
| Log out | Clears the logged-in teacher and ends every active outing in this classroom |

A second teacher-card tap closes the menu, unless a pass is currently printing.

### Pass out

Pass out is permission for one named student to go to one named room. It is not checkout and it is not an outing.

1. The teacher opens Pass Out.
2. The student taps a card or the teacher enters an ID.
3. The teacher types the destination room.
4. The reader prints a `PASS OUT` slip: date, time, this classroom, the teacher who tapped, and the room.

The teacher menu stays up and shows “Printing pass for …” until the printer finishes. A lookup miss (“no student found”) is shown on the menu. An empty room is refused before printing.

## What the room sees

The status line, refreshed about once a second, shows the first thing that applies:

1. A temporary confirmation or error (about 3.5 seconds for a success, about 7 seconds for an error).
2. The front student’s bathroom-line countdown, and how many are waiting.
3. The oldest active outing: type, student name, and elapsed time, plus a waiting count when the line is not empty.
4. Only the waiting count.
5. “Select your hall pass destination.”

The pill reads “System Ready” when nobody is out, or “1 Student Out” / “N Students Out”.

The header shows the current period. When someone is logged in, it also shows that teacher’s name, including during passing.

## Settings, not checkout

The gear asks for the settings PIN, then opens device setup: classroom id and label, teacher-card enrollment (name plus a tap), printer, reader port, student import, and manual update check. Changing the classroom id drops the bathroom line. Enrolling a teacher card does not require a classroom id. A teacher card enrolled on any reader is recognized on every reader.
