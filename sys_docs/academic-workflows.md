# Attendance, missing grades and announcements

Apply Alembic revision `018_academic_communication` before serving these routes. All paths below start at `/api` and use the existing bearer session. Use PostgreSQL and Redis. Delivery is through the in-app notification inbox. Render user content as plain text.

## Semester attendance

Call `GET /attendance/register?semester_id=<uuid>&course_title=linear%20algebra`. The title matches a literal substring without regard to case. Use `course_id` for an exact course. Show the course code alongside titles to distinguish matches.

- The register includes completed sessions within the semester's inclusive UTC calendar dates. Attendance sessions currently have no semester foreign key. Overlapping semester dates may include the same class.
- Lecturers see sessions they conducted. Department accounts see courses belonging to their department. Students see only their own marks. A student's registered course can include sessions with an empty records array, which means no mark is on file. Never render that as an absence.
- Staff can filter by `student_id` or `student_search` (name or student number). Additional filters include `from_date`, `to_date`, `status` (Present, Late, Absent, Excused), and `session_type` (in-person, hybrid, virtual).
- Page by session using `page` and `page_size` (1–50). Each item has the session ID, date, times, mode, course ID, code, title and matching records. Each record includes the student's ID, name and number, status, source, timestamp and record ID. `meta.total` counts sessions. `meta.stats` counts marks across every matching page. The rate is (present + late) / (present + late + absent), or null with no eligible marks. A status filter also narrows the denominator.

## Voluntary classroom presence

1. Set a venue and radius while the session is scheduled. Open it using the existing session action. The venue coordinates are fixed at opening.
2. On a live in-person or hybrid session, offer **Share nearby status for two minutes**. Explain who can see the name and student number. Request a fresh device location only after the student opts in. PUT to `/attendance/sessions/{session_id}/nearby` with JSON such as `{"latitude":5.65,"longitude":-0.19,"accuracy_m":12}`. Do not log request bodies or refresh sharing silently.
3. The session lecturer can GET the same path while live. Label the result **Recently shared nearby**. Redis stores a flag per session and student for 120 seconds. DELETE on the same path stops sharing immediately. A rejected distance or accuracy recheck clears the prior flag.
4. Keep **Scan QR** available independently. Existing proximity-enabled check-in still requires a location. For denied permission, poor GPS or no device, offer lecturer verification and manual entry. A client-provided position can be spoofed. Neither a location flag nor its absence determines attendance.

## Missing grades

Offer **Report missing grade** on a registered course. Prefill course and semester. POST to `/grade-cases` with the following shape.

```json
{
  "course_id": "<uuid>",
  "semester_id": "<uuid>",
  "component": "Quiz 2",
  "message": "I submitted on 11 November and the result is blank."
}
```

The default component is the final grade. Use consistent component names. A duplicate returns 409 and the existing case ID in `detail.case_id`. GET `/grade-cases` filters by course_id, student_id, semester_id, status, page and page_size. GET `/grade-cases/{id}` returns the case and chronological history. The reporting student, current course lecturer, course department and super administrators can access it. The lecturer assignment follows the current course because historical lecturer assignments are unavailable.

POST `/grade-cases/{id}/events` with `{"action":"review","version":1,"message":"Checking the submission register."}`. Use the latest version. Refresh on conflict and let the user review changes before resubmitting. All messages are visible to case participants.

| Actor | Available actions |
| --- | --- |
| Staff | review a new submission, request_info, resolve with explanation |
| Student | reply to an information request, withdraw an active case, confirm resolution, reopen a resolved, closed or withdrawn case |
| Either | comment or escalate an active case |

The assigned lecturer receives submissions. Missing active lecturers and escalations route notifications to department accounts, with active super administrators as fallback. Reopening escalates. A reply on an escalated case returns it to the escalated queue. Staff must verify the correction in the institution's grade system before resolving. The server has no gradebook or grade-release feed.

## Announcements

POST an audience object to `/announcements/preview`. Show the returned recipient count and selected filters before publishing. POST to `/announcements` with the same audience and optional count guard.

```json
{
  "title": "Revision session",
  "body": "Bring the practice sheet on Thursday.",
  "priority": "medium",
  "audience": {"group":"students","course_id":"<uuid>","programme_id":"<uuid>","level":200},
  "expected_count": 36
}
```

| Sender | Audience |
| --- | --- |
| Super administrator | all, departments (department accounts), staff (department accounts and lecturers), lecturers or students. Optional department_id filter |
| Department | all, staff, lecturers or students within its own department |
| Lecturer | students registered for any of their courses in the active semester, optionally narrowed to one assigned course |

Course, programme and level filters apply to students and intersect. Course targeting uses registered students in the active semester. Department membership includes students in programmes linked to that department. Programme and level filters use the student's profile. Only active accounts receive messages. A sender matching the audience is included. Priority can be low, medium or high. An empty audience or count mismatch returns 409. A count check cannot detect a change in membership with the same count.

GET `/announcements` for the inbox and `?sent=true` for publication history. GET `/announcements/{id}` as a recipient. The author or a super administrator can DELETE the same path to withdraw the item and remove inbox notifications. Previously viewed messages cannot be recalled. Notification entity types are `announcement` and `grade_case`. Use `entity_id` to open the detail and the notification ID for `/notifications/mark-read`.

## Verification

With the development dependencies installed, run `python -m pytest -o addopts= tests`. Set `HUB_TEST_URL` to a disposable asyncpg PostgreSQL URL to include integration tests. They create transaction-local test schemas and exercise migration upgrade, downgrade and reapplication. Presence tests use a Redis mock.
