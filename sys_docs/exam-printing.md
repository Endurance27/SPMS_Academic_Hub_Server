# Exam printing reservations

All endpoints use the existing authenticated session under `/api/exam-printing`. The calendar represents one shared printing facility. Each appointment is a specific date in Accra time (UTC). For multiple Mondays, send the individual dates. Apply migration `019_exam_printing` before enabling the feature.

## Publish a calendar

Only a super administrator can POST to `/slots`. This example creates two Monday appointments.

```json
{
  "slots": [
    {"day": "2027-01-11", "start": "07:30", "end": "09:30"},
    {"day": "2027-01-11", "start": "10:30", "end": "12:30"}
  ]
}
```

Supply 1–100 future intervals per batch using 24-hour time or an explicit AM/PM suffix. For 4:30 PM to 5:30 PM use `16:30`–`17:30` or `4:30 PM`–`5:30 PM`. Without a suffix, `04:30` means morning. Adjacent windows are allowed. Invalid intervals or overlaps within a batch return 422. A clash with an existing slot returns 409. Either the whole batch is saved or none of it is.

GET `/slots` with optional inclusive `from_date` and `to_date` (YYYY-MM-DD). Department accounts see only available slots. Administrators can filter by `status` using available, pending, approved, started or cancelled. Started covers all appointments at or past their start. Both calendar and request lists support `page` and `page_size` (default 25, maximum 100).

## Request and review

1. Department staff select an available appointment and POST to `/requests` with `{"slot_id":"<uuid>","paper_count":3,"estimated_pages":1200}`. Only the slot ID is required. Paper count means distinct papers. Estimated pages includes all copies. The department comes from the authenticated account. Keep exam content, filenames, credentials and links out of the booking and all reasons.
2. Show **Pending approval** with the appointment date and time. The first successful request holds the slot. On 409, refresh availability and offer another time. After a network timeout check the department's request list before retrying.
3. Administrators use GET `/requests?status=pending` to review upcoming requests in appointment order. GET `/requests/{id}` shows one request. The list supports appointment date filters, status, department_id and slot_id. Departments see only their own history. Another department's request ID returns 404.
4. POST to `/requests/{id}/review` with `{"decision":"approve"}` or `{"decision":"reject","reason":"Please choose a longer slot for this print volume."}`. Approval keeps the reservation. Rejection immediately frees it. Display the reason on the department's request detail with a link back to availability. A new request receives a new ID.
5. Pending requests become expired at the start time. Approved requests retain their decision for historical reporting. No booking changes are accepted from the start time onward.

## Changes and cancellations

Both actions require a nonblank reason of up to 500 characters, for example `{"reason":"Printer maintenance"}`.

- POST `/requests/{id}/release` to free an upcoming pending or approved booking. Department staff withdraw their own department's request. An administrator cancels it. The original decision remains visible.
- POST `/slots/{id}/cancel` as an administrator to close the appointment itself. This also cancels any active booking. Confirm this consequence in the UI. To reschedule, publish a new slot and let the department select it.

Active super administrators receive in-app notifications for requests and withdrawals. Active accounts in the booking department receive decisions and cancellations. Use the notification's printing_request entity ID to open the private detail. Audit entries identify the actor, action and entity. Free-text reasons stay off the general audit feed and notification preview.

## Testing

Set `HUB_TEST_URL` to a disposable PostgreSQL asyncpg URL and run `python -m pytest -o addopts= tests/test_exam_printing.py`. Database tests create isolated schemas, exercise the migration in both directions and issue concurrent HTTP requests using separate transactions. Without the URL, only payload validation tests run.
